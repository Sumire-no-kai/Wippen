"""Adapt the confined shell launcher to the MCP client's JSON-RPC streams."""

from base64 import b64encode
from contextlib import asynccontextmanager
import shlex
import subprocess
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
        self.redact = (
            (password.encode("ascii"), b64encode(f"wippen:{password}".encode("ascii"))) if password else ()
        )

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
async def confined_stdio(server, workspace, managed, timeout, notice):
    """Keep the process, namespace mount targets and broker in one lifetime."""
    command = "exec " + shlex.join([server.command, *server.args])
    with managed_launch(workspace, workspace.primary, command, managed) as launch:
        argv, environment, inherited, lifetime, transfer = launch
        with subprocess.Popen(
            argv, cwd=workspace.primary, env=environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            pass_fds=inherited, start_new_session=True,
        ) as process:
            try:
                deadline = monotonic() + timeout
                if lifetime is not None and not lifetime.arm(deadline):
                    raise ToolError("The MCP sandbox did not start in time.")
                if transfer is not None:
                    transfer.attach(managed, deadline)
                yield _Output(process.stdout, managed.password if managed is not None else None), _Input(process.stdin)
            finally:
                # Popen has not reaped the process yet, so its PID still pins
                # the group. Kill the group before closing either pipe.
                _kill_group(process.pid)
                process.wait()
                if lifetime is not None:
                    lifetime.confirm_stopped()
                    lifetime.reconcile(notice)
