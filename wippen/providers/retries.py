"""Translate provider transport diagnostics into portable retry decisions."""

import errno
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import isfinite

import httpx2

from ..core.messages import ModelError, RetryableModelError


@dataclass
class StreamUsage:
    """Keep a terminal usage report even if the stream fails before it closes."""

    usage: dict | None = None
    tokens: int | None = None
    service_tier: str | None = None

    def __enter__(self):
        return self

    def __exit__(self, kind, error, traceback):
        if self.usage is not None and isinstance(error, (ModelError, KeyboardInterrupt)):
            error.reported_usage = self


_DNS_ERRORS = {value: name for name, value in vars(socket).items()
               if name.startswith("EAI_") and isinstance(value, int)}
_DNS_ERRORS[socket.EAI_NONAME] = "EAI_NONAME"
_RATE_LIMIT = frozenset({"rate_limit", "rate_limit_error", "rate_limit_exceeded", "resource_exhausted", "429"})
_SERVER_ERROR = frozenset({"overloaded", "overloaded_error", "server_error", "api_error", "internal",
                           "internal_server_error", "unavailable", "service_unavailable", "500", "502", "503", "504", "529"})
TRANSIENT_STREAM_CODES = _RATE_LIMIT | _SERVER_ERROR


def http_retry(status: int, headers: Mapping[str, str], *, operation: str = "generation") -> RetryableModelError | None:
    """Allow only throttling and server errors to retry based on status."""
    if status != 429 and not 500 <= status <= 599:
        return None
    kind = "rate_limit" if status == 429 else "server_error"
    return RetryableModelError(kind, f"The provider {operation} returned HTTP {status}.",
                               _retry_after(headers.get("retry-after"))).rejected_http()


def stream_retry(code: str | None) -> RetryableModelError | None:
    """Classify explicit transient errors from a provider's stream envelope."""
    if code in _RATE_LIMIT:
        return RetryableModelError("rate_limit", "The provider stream reported rate limiting.")
    if code in _SERVER_ERROR:
        return RetryableModelError("server_error", "The provider stream reported a temporary server error.")
    return None


def transport_retry(exc: Exception | None = None, *, timeout: bool, message: str | None = None,
                    provisional_output: bool = False) -> RetryableModelError:
    cause = _transport_cause(exc) if exc is not None else None
    kind, default = (("timeout", "The provider connection timed out.") if timeout
                     else ("connection", "The provider connection failed."))
    return RetryableModelError(kind, message or default, transport_cause=cause, provisional_output=provisional_output)


def _transport_cause(exc: Exception) -> dict[str, str]:
    """Read only exception types and numeric OS codes from wrapped exceptions."""
    transport = None
    os_error = None
    current: BaseException | None = exc
    for _ in range(8):
        if current is None:
            break
        if transport is None and isinstance(current, httpx2.TransportError):
            transport = current
        if os_error is None and isinstance(current, OSError):
            # Resolver codes are a separate number space from errno.
            names = _DNS_ERRORS if isinstance(current, socket.gaierror) else errno.errorcode
            if isinstance(current.errno, int):
                os_error = names.get(current.errno)
        cause = current.__cause__
        # The HTTP connection pool can clear __cause__ when re-raising, but
        # its transport error still wraps the original OSError as one object.
        if cause is None and len(current.args) == 1 and isinstance(current.args[0], OSError):
            cause = current.args[0]
        current = cause
    result = {"exception": type(transport if transport is not None else exc).__name__}
    if os_error is not None:
        result["os_error"] = os_error
    return result


def _retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        delay = float(value)
    except ValueError:
        try:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            delay = (deadline - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0.0, delay) if isfinite(delay) else None
