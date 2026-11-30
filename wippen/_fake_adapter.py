"""Fixed response for the offline CLI smoke test."""


def complete(_task: str) -> str:
    """Return a fixed reply without calling either provider."""
    return "Offline smoke test. No model was called."
