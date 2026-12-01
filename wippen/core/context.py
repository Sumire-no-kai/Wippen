"""Budget one outgoing request using the selected model's context limits."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from .messages import Conversation

Reply = TypeVar("Reply")
DEFAULT_OUTPUT_TOKENS = 4096


@dataclass(frozen=True)
class ContextLimits:
    """A model's combined context limit and any separate input or output limits."""

    window_tokens: int
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    native_window_tokens: int | None = None

    def allowed_input(self, output_tokens: int) -> int:
        """Reserve the full generation allowance before admitting any input."""
        remaining = self.window_tokens - output_tokens
        return remaining if self.max_input_tokens is None else min(remaining, self.max_input_tokens)

    def hard_input_limit(self) -> int:
        """Return the native ceiling before reserving generation output or applying a test window."""
        window = self.native_window_tokens or self.window_tokens
        return window if self.max_input_tokens is None else min(window, self.max_input_tokens)


@dataclass(frozen=True)
class InputCount:
    """Report the input the provider counted, including its pre-edit count when available."""

    tokens: int
    before_edits: int | None = None


@dataclass(frozen=True)
class PreparedTurn(Generic[Reply]):
    """Bind counting and generation to the same prepared protocol payload."""

    output_tokens: int
    count_input: Callable[[], InputCount] | None
    send: Callable[[Callable[[], None], Callable[[str], None]], Reply]
    compact: Callable[[], "CompactedTurn[Reply]"] | None = None


@dataclass(frozen=True)
class CompactedTurn(Generic[Reply]):
    """A provider-approved replacement plus the data needed to audit its cost."""

    prepared: PreparedTurn[Reply]
    conversation: Conversation
    usage: dict[str, object] | None
    tokens: int
    stop_reason: str
    retained_tool_batch: bool = False
    service_tier: str | None = None


@dataclass(frozen=True)
class ContextPolicy:
    """Optional manual turn boundary and post-cleaning automatic threshold."""

    compact_after_turn: int | None = None
    compact_at: int | None = None

    def reason(
        self, turn: int, input_tokens: int, allowed_input: int, *, allow_tools: bool,
    ) -> str | None:
        """Honor an explicit request, but skip speculative compaction before a fitting final turn."""
        if self.compact_after_turn == turn - 1:
            return "manual"
        if not allow_tools and input_tokens <= allowed_input:
            return None
        if self.compact_at is not None and input_tokens >= min(self.compact_at, allowed_input):
            return "automatic"
        return None


# Model limits from the official model pages checked on 2026-11-30.
MODEL_LIMITS = {
    "claude-haiku-5-5": ContextLimits(1_000_000, max_output_tokens=128_000),
    "gpt-6.2-sol": ContextLimits(1_050_000, 922_000, 128_000),
    # Gemini 3 has independent input and output budgets. Using their sum here
    # lets allowed_input reserve the output while keeping the entire input cap.
    # https://aistudio.google.com/docs/models/gemini-3.8-flash and
    # https://aistudio.google.com/docs/tokens#context-window, checked 2026-12-01.
    "gemini-3.8-flash": ContextLimits(1_048_576 + 65_536, 1_048_576, 65_536),
}
