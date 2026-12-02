"""Translate provider transport diagnostics into portable retry decisions."""

from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import isfinite

from ..core.messages import RetryableModelError


def http_retry(status: int, headers: Mapping[str, str]) -> RetryableModelError | None:
    """Allow only throttling and server errors to retry based on status."""
    if status != 429 and not 500 <= status <= 599:
        return None
    kind = "rate_limit" if status == 429 else "server_error"
    return RetryableModelError(kind, f"The provider returned HTTP {status}.", _retry_after(headers.get("retry-after")))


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
    return max(0.0, delay) if isfinite(delay) and delay <= 2**31 - 1 else None
