"""Apply an absolute child deadline to synchronous provider I/O."""

from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic, sleep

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


def _bounded(deadline, timeout, expired, operation):
    """Run one blocking wait, limited by the operation's timeout and the deadline."""
    limit = _remaining(deadline, timeout, expired)
    try:
        return operation(limit)
    except httpcore2.TimeoutException:
        if limit != timeout:
            # The deadline bounded this wait, which can end slightly early on
            # a coarse clock. Return once it has passed, so the session's own
            # deadline check agrees and the loop records no retry.
            sleep(max(0.0, deadline - monotonic()))
        raise


class _DeadlineStream(httpcore2.NetworkStream):
    def __init__(self, stream, deadline):
        self.stream = stream
        self.deadline = deadline

    def read(self, max_bytes, timeout=None):
        return _bounded(self.deadline, timeout, httpcore2.ReadTimeout, lambda limit: self.stream.read(max_bytes, limit))

    def write(self, buffer, timeout=None):
        _bounded(self.deadline, timeout, httpcore2.WriteTimeout, lambda limit: self.stream.write(buffer, limit))

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        stream = _bounded(self.deadline, timeout, httpcore2.ConnectTimeout,
                          lambda limit: self.stream.start_tls(ssl_context, server_hostname, limit))
        return _DeadlineStream(stream, self.deadline)

    def get_extra_info(self, info):
        return self.stream.get_extra_info(info)

    def close(self):
        self.stream.close()


class _DeadlineBackend(httpcore2.NetworkBackend):
    def __init__(self, backend, deadline):
        self.backend = backend
        self.deadline = deadline

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        stream = _bounded(self.deadline, timeout, httpcore2.ConnectTimeout,
                          lambda limit: self.backend.connect_tcp(host, port, limit, local_address, socket_options))
        return _DeadlineStream(stream, self.deadline)

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        stream = _bounded(self.deadline, timeout, httpcore2.ConnectTimeout,
                          lambda limit: self.backend.connect_unix_socket(path, limit, socket_options))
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
