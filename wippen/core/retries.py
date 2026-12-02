"""Bound retry delays for model operations."""

from collections.abc import Callable
from time import monotonic, sleep

from .messages import RetryableModelError


def retry_delay(error: RetryableModelError, attempt: int) -> float | None:
    delay = error.retry_after or 0.0
    if attempt >= 5 or delay > 120:
        return None
    return max(float(2 ** (attempt - 1)), delay)


def wait_for_retry(delay: float, should_cancel: Callable[[], bool] | None) -> None:
    if should_cancel is None:
        sleep(delay)
        return
    deadline = monotonic() + delay
    while (remaining := deadline - monotonic()) > 0:
        if should_cancel():
            raise KeyboardInterrupt
        sleep(min(remaining, 0.1))
    if should_cancel():
        raise KeyboardInterrupt


def billing_failure(error: BaseException) -> str:
    return "http_rejected" if getattr(error, "http_rejected", False) else "unknown"
