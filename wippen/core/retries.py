"""Bound retry delays for model operations."""

from collections.abc import Callable
from random import uniform
from time import monotonic, sleep

from .events import EventLog
from .messages import RetryableModelError


MAX_RETRY_DELAY = 120.0


def retry_delay(error: RetryableModelError, attempt: int) -> float | None:
    retry_after = error.retry_after or 0.0
    if attempt >= 5 or retry_after > MAX_RETRY_DELAY:
        return None
    minimum = max(float(2 ** (attempt - 1)), retry_after)
    spread = min(minimum / 4, 1.0, MAX_RETRY_DELAY - minimum)
    return minimum + uniform(0.0, spread)


def wait_for_retry(
    delay: float, should_cancel: Callable[[], bool] | None, log: EventLog, event: str, **fields,
) -> None:
    """Wait before the next attempt and record the elapsed delay, including an interrupted wait."""
    if should_cancel is not None and should_cancel():
        raise KeyboardInterrupt
    started = monotonic()
    try:
        if should_cancel is None:
            sleep(delay)
        else:
            deadline = started + delay
            while (remaining := deadline - monotonic()) > 0:
                sleep(min(remaining, 0.1))
                if should_cancel():
                    raise KeyboardInterrupt
    except KeyboardInterrupt:
        log.append(event, **fields, delay_seconds=monotonic() - started, interrupted=True)
        raise
    else:
        log.append(event, **fields, delay_seconds=monotonic() - started)


def billing_failure(error: BaseException) -> str:
    return "http_rejected" if getattr(error, "http_rejected", False) else "unknown"
