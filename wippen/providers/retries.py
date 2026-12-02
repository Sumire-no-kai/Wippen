"""Translate provider transport diagnostics into portable retry decisions."""

from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import isfinite

from ..core.messages import RetryableModelError


def http_retry(status: int, headers: Mapping[str, str], *, operation: str = "generation") -> RetryableModelError | None:
    """Allow only throttling and server errors to retry based on status."""
    if status != 429 and not 500 <= status <= 599:
        return None
    kind = "rate_limit" if status == 429 else "server_error"
    return RetryableModelError(kind, f"The provider {operation} returned HTTP {status}.",
                               _retry_after(headers.get("retry-after"))).rejected_http()


def stream_retry(code: str | None) -> RetryableModelError | None:
    """Classify explicit transient errors from a provider's stream envelope."""
    if code in {"rate_limit", "rate_limit_error", "rate_limit_exceeded", "resource_exhausted", "429"}:
        return RetryableModelError("rate_limit", "The provider stream reported rate limiting.")
    if code in {"overloaded", "overloaded_error", "server_error", "api_error", "internal",
                "internal_server_error", "unavailable", "service_unavailable", "500", "502", "503", "504", "529"}:
        return RetryableModelError("server_error", "The provider stream reported a temporary server error.")
    return None


def transport_retry(*, timeout: bool, message: str | None = None) -> RetryableModelError:
    if timeout:
        return RetryableModelError("timeout", message or "The provider connection timed out.")
    return RetryableModelError("connection", message or "The provider connection failed.")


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
