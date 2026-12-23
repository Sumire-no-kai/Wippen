"""Budget one outgoing request using the selected model's context limits."""

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Generic, TypeVar

from .attachments import ContentBlock, ImageBlock, PdfBlock
from .messages import AssistantMessage, Conversation, ToolMessage, UserMessage, message_record

if TYPE_CHECKING:
    from .tool_registry import ToolDefinition

Reply = TypeVar("Reply")
DEFAULT_OUTPUT_TOKENS = 4096
UNKNOWN_MODEL_OUTPUT = 32_000
MAX_DEFAULT_OUTPUT = 256_000
OUTPUT_RESERVE = 1_024
ESTIMATED_MEDIA_TOKENS = 2_048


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

    def reserve(self, output_cap: int) -> int:
        """Keep a small generation allowance at admission on every turn."""
        return min(OUTPUT_RESERVE, output_cap, self.window_tokens - 1)

    def fit_output(self, output_cap: int, input_tokens: int, *, measured: bool) -> int:
        """Apply a 1% window margin and 15% margin on estimated input."""
        input_with_margin = input_tokens if measured else (input_tokens * 115 + 99) // 100
        room = self.window_tokens * 99 // 100 - input_with_margin
        return min(output_cap, max(self.reserve(output_cap), room))

    def hard_input_limit(self) -> int:
        """Return the native ceiling before reserving generation output or applying a test window."""
        window = self.native_window_tokens or self.window_tokens
        return window if self.max_input_tokens is None else min(window, self.max_input_tokens)


@dataclass(frozen=True)
class InputCount:
    """Report the input the provider counted, including the input sent to compaction."""

    tokens: int
    compaction_tokens: int | None = None
    diagnostics: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class PreparedTurn(Generic[Reply]):
    """Bind counting and generation to the same prepared protocol payload."""

    output_tokens: int
    count_input: Callable[[], InputCount] | None
    send: Callable[[Callable[[], None], Callable[[str], None]], Reply]
    compact: Callable[[], "CompactedTurn[Reply]"] | None = None
    send_at_limit: Callable[[int, Callable[[], None], Callable[[str], None]], Reply] | None = None

    def with_output_limit(self, tokens: int) -> "PreparedTurn[Reply]":
        if self.send_at_limit is None:
            return self
        return replace(self, output_tokens=tokens, send=partial(self.send_at_limit, tokens))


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
        if input_tokens >= self.threshold(allowed_input):
            return "automatic"
        return None

    def threshold(self, allowed_input: int) -> int:
        return min(self.compact_at, allowed_input) if self.compact_at is not None else max(1, allowed_input * 9 // 10)

    def cooldown(self, allowed_input: int) -> int:
        """Growth since the last compacted window before another automatic compaction.

        A summary that cannot shrink the window below the threshold, for example
        because the retained tool batch is large, would otherwise compact again on
        every turn. The wait scales with the threshold rather than the window, so a
        `compact_at` far below the window still holds after the first compaction.
        """
        return max(1, self.threshold(allowed_input) // 10)


class ContextMeter:
    """Anchor a local estimate to the last known input size in this conversation."""

    def __init__(self) -> None:
        self._anchor: Conversation | None = None
        self._input_tokens: int = 0
        self.last_compaction_tokens: int | None = None

    def compacted(self, conversation: Conversation, tokens: int | None) -> None:
        """Retain the post-compaction anchor and the independent cooldown baseline."""
        self.last_compaction_tokens = tokens
        self.observe(conversation, tokens)

    def observe(self, conversation: Conversation, tokens: int | None) -> None:
        if type(tokens) is int and tokens >= 0:
            self._anchor, self._input_tokens = conversation, tokens

    def estimate(self, conversation: Conversation, tools: tuple[dict, ...], prefix: str) -> int:
        anchor = self._anchor
        if (anchor is not None and anchor.checkpoint is conversation.checkpoint
                and len(anchor.messages) <= len(conversation.messages)
                and all(old is new for old, new in zip(anchor.messages, conversation.messages))):
            return self._input_tokens + sum(_message_tokens(message) for message in conversation.messages[len(anchor.messages):])
        items = conversation.checkpoint.items if conversation.checkpoint else ()
        checkpoint = _text_tokens(json.dumps(items, ensure_ascii=False)) if items else 0
        # A compacted window sends the loaded definitions again, except where
        # the provider's own checkpoint already carries them.
        restored = _definition_tokens(tool for tool in conversation.restored_tools if not _contains(items, tool.parameters))
        return (
            _text_tokens(prefix) + _text_tokens(json.dumps(tools, ensure_ascii=False)) + checkpoint + restored
            + sum(_message_tokens(message) for message in conversation.messages)
        )


def _text_tokens(text: str) -> int:
    return (len(text.encode("utf-8")) + 2) // 3


def _definition_tokens(definitions: Iterable["ToolDefinition"]) -> int:
    """Estimate the schemas that a request carries besides its startup tools."""
    return sum(
        8 + _text_tokens(json.dumps({"name": tool.name, "description": tool.description, "parameters": tool.parameters},
                                    ensure_ascii=False))
        for tool in definitions
    )


def _contains(value: object, wanted: object) -> bool:
    """Whether a JSON value holds `wanted` at any depth."""
    if value == wanted:
        return True
    children = value.values() if isinstance(value, dict) else value if isinstance(value, (list, tuple)) else ()
    return any(_contains(child, wanted) for child in children)


def _content_tokens(text: str, blocks: tuple[ContentBlock, ...]) -> int:
    # The text projection already includes any text blocks, including image
    # placeholders. Only binary media needs the extra flat allowance.
    media_count = sum(isinstance(block, (ImageBlock, PdfBlock)) for block in blocks)
    return _text_tokens(text) + ESTIMATED_MEDIA_TOKENS * media_count


def _message_tokens(message: UserMessage | AssistantMessage | ToolMessage) -> int:
    """Estimate text and protocol framing. Media absence is never assumed."""
    if isinstance(message, UserMessage):
        return 8 + _content_tokens(message.text, message.content_blocks)
    if isinstance(message, ToolMessage):
        return (8 + sum(8 + _content_tokens(result.text, result.content_blocks) for result in message.results)
                + _definition_tokens(message.loaded_tools))
    return 8 + _text_tokens(json.dumps(message_record(message), ensure_ascii=False))
