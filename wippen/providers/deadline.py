"""Apply an absolute child deadline to synchronous provider I/O."""

from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

import httpcore2
import httpx2


child_deadline: ContextVar[float | None] = ContextVar("child_deadline", default=None)


@contextmanager
def child_request_scope(deadline: float | None):
    inherited = child_deadline.get()
    if inherited is not None:
        deadline = inherited if deadline is None else min(inherited, deadline)
    token = child_deadline.set(deadline)
    try:
        yield deadline
    finally:
        child_deadline.reset(token)


def _remaining(deadline, timeout, expired):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise expired("The child session deadline expired.")
    return remaining if timeout is None else min(timeout, remaining)


class _DeadlineStream(httpcore2.NetworkStream):
    def __init__(self, stream, deadline):
        self.stream = stream
        self.deadline = deadline

    def read(self, max_bytes, timeout=None):
        return self.stream.read(max_bytes, _remaining(self.deadline, timeout, httpcore2.ReadTimeout))

    def write(self, buffer, timeout=None):
        self.stream.write(buffer, _remaining(self.deadline, timeout, httpcore2.WriteTimeout))

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        limit = _remaining(self.deadline, timeout, httpcore2.ConnectTimeout)
        return _DeadlineStream(self.stream.start_tls(ssl_context, server_hostname, limit), self.deadline)

    def get_extra_info(self, info):
        return self.stream.get_extra_info(info)

    def close(self):
        self.stream.close()


class _DeadlineBackend(httpcore2.NetworkBackend):
    def __init__(self, backend, deadline):
        self.backend = backend
        self.deadline = deadline

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        limit = _remaining(self.deadline, timeout, httpcore2.ConnectTimeout)
        stream = self.backend.connect_tcp(host, port, limit, local_address, socket_options)
        return _DeadlineStream(stream, self.deadline)

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        limit = _remaining(self.deadline, timeout, httpcore2.ConnectTimeout)
        stream = self.backend.connect_unix_socket(path, limit, socket_options)
        return _DeadlineStream(stream, self.deadline)

    def sleep(self, seconds):
        self.backend.sleep(_remaining(self.deadline, seconds, httpcore2.ConnectTimeout))


def limit_client(client: httpx2.Client, deadline: float) -> None:
    """Wrap the existing transports before the child client opens a connection."""
    # HTTPX does not expose backend injection. Keep the SDK's configured
    # transports (including proxy routes, TLS and retries) and replace just
    # the backend of its pinned HTTPX/httpcore pools.
    transports = (client._transport, *client._mounts.values())
    for transport in transports:
        if isinstance(transport, httpx2.HTTPTransport):
            pool = transport._pool
            if not isinstance(pool._network_backend, _DeadlineBackend):
                pool._network_backend = _DeadlineBackend(pool._network_backend, deadline)
