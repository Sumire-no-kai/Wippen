"""Transfer an isolated loopback listener to the trusted broker on Linux."""

from array import array
from contextlib import contextmanager
import os
import selectors
import socket
from time import monotonic

from ..core.tool_registry import ToolError

# Only this trusted bootstrap receives the anonymous transfer socket. It
# closes it and the listener before replacing itself with the user's shell.
_BOOTSTRAP = """
from array import array
import os
import socket
import sys

with socket.socket(fileno=int(sys.argv[1])) as channel:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(32)
        port = listener.getsockname()[1]
        channel.sendmsg([b"L"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array("i", [listener.fileno()]))])
        if channel.recv(1) != b"L":
            sys.exit("Wippen could not attach the sandbox proxy.")

proxy = f"http://127.0.0.1:{port}"
for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
    os.environ[key] = proxy
os.execv("/bin/sh", ["/bin/sh", "-c", sys.argv[2]])
"""


@contextmanager
def linux_proxy_listener():
    host, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with host, child:
        yield _ListenerTransfer(host, child)


class _ListenerTransfer:
    def __init__(self, host, child):
        self.host = host
        self.child = child

    def wrap(self, command):
        # Use the distribution interpreter in isolated mode. A checkout's
        # virtualenv or startup customization must not run with the channel.
        return ["/usr/bin/python3", "-I", "-S", "-c", _BOOTSTRAP, str(self.child.fileno()), command]

    def attach(self, network, deadline):
        self.child.close()
        descriptors = array("i")
        collected = []
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.host, selectors.EVENT_READ)
                if not selector.select(max(0, deadline - monotonic())):
                    raise ToolError("The Linux sandbox did not provide its proxy listener in time.")
            data, ancillary, flags, _ = self.host.recvmsg(1, socket.CMSG_SPACE(descriptors.itemsize),
                                                         socket.MSG_CMSG_CLOEXEC)
            for level, kind, payload in ancillary:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    descriptors.frombytes(payload[:len(payload) // descriptors.itemsize * descriptors.itemsize])
                    collected.extend(descriptors)
                    del descriptors[:]
            if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or data != b"L" or len(collected) != 1:
                raise ToolError("The Linux sandbox did not supply a valid proxy listener.")
            with socket.socket(fileno=collected[0]) as listener:
                collected.clear()
                if (listener.family != socket.AF_INET or listener.getsockname()[0] != "127.0.0.1"
                        or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
                    raise ToolError("The Linux sandbox supplied an unexpected proxy listener.")
                # asyncio owns the duplicate until the broker closes. Acknowledge
                # startup only after the listener is registered on its loop.
                duplicate = listener.dup()
                try:
                    network.open(duplicate)
                except BaseException:
                    duplicate.close()
                    raise
            self.host.sendall(b"L")
        finally:
            for fd in collected:
                os.close(fd)
            self.host.close()
