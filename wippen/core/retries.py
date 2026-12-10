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
    delay: float, should_cancel: Callable[[], bool] | None, log: EventLog, *,
    turn: int, attempt: int, error_class: str, operation: str | None = None,
    transport_cause: dict[str, str] | None = None,
) -> None:
    """Wait before the next attempt and record the elapsed delay, including an interrupted wait."""
    if should_cancel is not None and should_cancel():
        raise KeyboardInterrupt
    started = monotonic()
    interrupted = False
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
        interrupted = True
        raise
    finally:
        fields = {"turn": turn, "attempt": attempt, "error_class": error_class, "delay_seconds": monotonic() - started}
        if interrupted:
            fields["interrupted"] = True
        if operation is None:
            if transport_cause is not None:
                fields["transport_cause"] = transport_cause
            log.append("model.retry", **fields)
        else:
            log.append("context.retry", operation=operation, **fields)


def billing_failure(error: BaseException) -> str:
    return "http_rejected" if getattr(error, "http_rejected", False) else "unknown"
