"""Provider-neutral conversation data and the boundary with native replay."""

import json
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Literal

from .saved_outputs import SavedOutput
from .attachments import AttachmentStore, ContentBlock, ImageBlock, MediaBlock, PdfBlock, TextBlock, encode_blocks, text_projection

if TYPE_CHECKING:
    from .tool_registry import ToolDefinition

ProtocolName = str
FINAL_TURN = "This is the last turn. Use the information you have, and say what is still missing."


def valid_text(value):
    """Join split surrogate pairs and replace single halves with U+FFFD, at any depth.

    A model or a file name can contain half a character. UTF-8 cannot encode it,
    so in the history it would make every later request fail.
    """
    if isinstance(value, str):
        try:
            value.encode()
        except UnicodeEncodeError:
            return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    elif isinstance(value, dict):
        return {valid_text(key): valid_text(item) for key, item in value.items()}
    elif isinstance(value, (list, tuple)):
        return type(value)([valid_text(item) for item in value])
    return value


@dataclass(frozen=True)
class ToolCall:
    """A call identified by the ID needed for its result."""

    id: str
    name: str
    arguments: object

    def __post_init__(self) -> None:
        for name in ("id", "name", "arguments"):
            object.__setattr__(self, name, valid_text(getattr(self, name)))


@dataclass(frozen=True)
class ToolResult:
    """Content to return to a particular call, including recoverable errors."""

    call_id: str
    text: str
    is_error: bool = False
    content_blocks: tuple[ContentBlock, ...] = ()
    saved_output: SavedOutput | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "call_id", valid_text(self.call_id))
        _check_content(self)

    @classmethod
    def from_blocks(cls, call_id: str, blocks: tuple[ContentBlock, ...], is_error: bool = False) -> "ToolResult":
        return cls(call_id, text_projection(blocks), is_error, _without_empty_text(blocks))

    def as_text(self) -> str:
        """Carry error metadata through protocols whose tool output is only text."""
        if self.is_error:
            return json.dumps({"is_error": True, "message": self.text})
        return self.text


def omitted_tool_media(block: MediaBlock) -> TextBlock:
    return TextBlock(f"[Attachment omitted: {block.media_type} is unsupported in tool results on this endpoint.]")


def replace_tool_media(result: ToolResult, block_index: int) -> ToolResult:
    """Keep sibling parts and the call ID when one rejected attachment has to be omitted."""
    blocks = list(result.content_blocks)
    if not 0 <= block_index < len(blocks) or not isinstance(blocks[block_index], (ImageBlock, PdfBlock)):
        raise ModelError("The refused part does not identify an attachment in this tool result.")
    blocks[block_index] = omitted_tool_media(blocks[block_index])
    return ToolResult.from_blocks(result.call_id, tuple(blocks), is_error=True)


class ModelError(Exception):
    """A model operation could not produce a usable response."""

    # A transport error or a status embedded in a successful stream is
    # different from an actual HTTP rejection.
    http_rejected = False
    # Names and argument strings omitted from the reply, for audit only.
    refused_calls: tuple[tuple[str, str], ...] = ()
    stream_error: dict[str, str | bool | None] | None = None

    def rejected_http(self) -> "ModelError":
        self.http_rejected = True
        return self


class MediaRejected(ModelError):
    """A structured provider diagnostic identified a particular encoded media part."""

    def __init__(self, message: str, *, message_index: int, block_index: int, call_id: str | None = None):
        super().__init__(message)
        self.message_index = message_index
        self.block_index = block_index
        self.call_id = call_id


class ContextWindowError(ModelError):
    """The provider rejected a request because its context window was exceeded."""


class RetryableModelError(ModelError):
    """A transient failure. The loop retries it before any output.

    An adapter sets `provisional_output` when a cut stream held only reasoning
    and calls to Wippen's own tools. Nothing was shown or run, so the loop may
    then replay the request once.
    """

    def __init__(self, kind: str, message: str, retry_after: float | None = None, *,
                 transport_cause: dict[str, str] | None = None, provisional_output: bool = False):
        super().__init__(message)
        self.kind = kind
        self.retry_after = retry_after
        self.transport_cause = transport_cause
        self.provisional_output = provisional_output


class CompactionError(ModelError):
    """A completed compaction call supplied usage but no usable summary."""

    def __init__(self, stop_reason: str, usage: dict, tokens: int, *, service_tier: str | None = None, context_overflow: bool = False):
        """Keep the provider status and billed tokens available to the loop."""
        super().__init__(f"Compaction did not return a usable summary ({stop_reason}).")
        self.stop_reason = stop_reason
        self.usage = usage
        self.tokens = tokens
        self.service_tier = service_tier
        self.context_overflow = context_overflow


@dataclass(frozen=True)
class NativeContent:
    """Ordered provider items retained for replay by the protocol that emitted them."""

    protocol: ProtocolName
    items: tuple[dict, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", valid_text(self.items))

    def for_protocol(self, protocol: ProtocolName) -> tuple[dict, ...]:
        """Check ownership before forwarding the opaque items without rewriting them."""
        if self.protocol != protocol:
            raise ModelError("Conversation contains continuation data for a different protocol.")
        return self.items


@dataclass(frozen=True)
class UserMessage:
    """User input, a task reminder appended during compaction, or the last-turn note.

    A `final_turn` note is committed after the response it preceded, so a
    conversation that continues keeps the prefix that was actually sent.
    """

    text: str
    kind: Literal["input", "compaction_resume", "final_turn"] = "input"
    content_blocks: tuple[ContentBlock, ...] = ()

    def __post_init__(self) -> None:
        _check_content(self)

    @classmethod
    def from_blocks(cls, blocks: tuple[ContentBlock, ...]) -> "UserMessage":
        return cls(text_projection(blocks), content_blocks=_without_empty_text(blocks))


def _without_empty_text(blocks: tuple[ContentBlock, ...]) -> tuple[ContentBlock, ...]:
    """Omit empty text parts on new submissions while preserving whitespace and archived input."""
    return tuple(block for block in blocks if not isinstance(block, TextBlock) or block.text)


def _check_content(message: UserMessage | ToolResult) -> None:
    blocks = message.content_blocks
    if blocks != () and text_projection(blocks) != message.text:
        raise ValueError("The text projection must match its content blocks.")
    if all(isinstance(block, TextBlock) for block in blocks):
        # Text-only requests and v1 logs use one string. A pair can span two parts.
        object.__setattr__(message, "text", valid_text(message.text))
        object.__setattr__(message, "content_blocks", ())
        return
    blocks = tuple(replace(block, text=valid_text(block.text)) if isinstance(block, TextBlock) else block for block in blocks)
    object.__setattr__(message, "content_blocks", blocks)
    object.__setattr__(message, "text", text_projection(blocks))


@dataclass(frozen=True)
class AssistantMessage:
    """Visible text and calls for the loop, with an opaque snapshot for replay."""

    text: str
    calls: tuple[ToolCall, ...] = ()
    native: NativeContent | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "text", valid_text(self.text))


@dataclass(frozen=True)
class ToolMessage:
    """One complete batch of tool results, in the order of the original calls."""

    results: tuple[ToolResult, ...]
    # A definition is visible only after all results from this batch. Keeping
    # both together makes the replay position independent of the adapter.
    loaded_tools: tuple["ToolDefinition", ...] = ()


Message = UserMessage | AssistantMessage | ToolMessage


@dataclass(frozen=True)
class Conversation:
    """The active window owned by the loop, with an optional native checkpoint."""

    task: str
    messages: tuple[Message, ...]
    checkpoint: NativeContent | None = None
    # Track the definitions restored from before the current tool batches.
    # The adapter chooses how to transmit them alongside its checkpoint.
    restored_tools: tuple["ToolDefinition", ...] = ()
    constraints: tuple[str, ...] = ()

    def loaded_tool_definitions(self) -> tuple["ToolDefinition", ...]:
        """Collect published schemas to carry into a replacement window when needed."""
        appended = tuple(
            definition
            for message in self.messages if isinstance(message, ToolMessage)
            for definition in message.loaded_tools
        )
        return self.restored_tools + appended

    @classmethod
    def start(cls, task: str | UserMessage) -> "Conversation":
        """Seed a new run with the same task later used by a compaction reminder."""
        message = task if isinstance(task, UserMessage) else UserMessage(task)
        return cls(message.text, (message,))

    def latest_input(self) -> str | None:
        """Return the most recent actual user message still in the window."""
        return next((message.text for message in reversed(self.messages)
                     if isinstance(message, UserMessage) and message.kind == "input"), None)

    def append(self, message: Message) -> "Conversation":
        """Create a snapshot without mutating history bound to a prepared request."""
        return replace(self, messages=(*self.messages, message))


@dataclass(frozen=True)
class ModelReply:
    """One terminal model response with normalized control and raw metering."""

    message: AssistantMessage
    stop_reason: Literal["end_turn", "tool_use", "max_tokens", "refusal", "incomplete", "context_limit", "error"]
    provider_stop_reason: str
    usage: dict[str, object] | None
    tokens: int | None
    provider_detail: str | None = None
    context_edits: dict[str, object] | None = None
    service_tier: str | None = None
    input_tokens: int | None = None
    replayable: bool = True  # False when the native reply cannot be sent on a subsequent request.
    refused_calls: tuple[tuple[str, str], ...] = ()


def content_fields(message: UserMessage | ToolResult, store: AttachmentStore | None, *, key: str = "content_blocks") -> dict:
    """Serialize only mixed or media-only input, after publishing its final bytes."""
    if not message.content_blocks:
        return {}
    if store is None:
        raise ValueError("An attachment store is required to record media.")
    return {key: encode_blocks(message.content_blocks, store)}


def result_record(result: ToolResult, store: AttachmentStore | None = None) -> dict:
    record = {"call_id": result.call_id, "text": result.text, "is_error": result.is_error, **content_fields(result, store)}
    if result.saved_output is not None:
        record["saved_output"] = asdict(result.saved_output)
    return record


def message_record(message: Message, store: AttachmentStore | None = None) -> dict:
    """Serialize core fields explicitly and keep provider-native items verbatim."""
    if isinstance(message, UserMessage):
        return {"role": "user", "text": message.text, "kind": message.kind, **content_fields(message, store)}
    if isinstance(message, AssistantMessage):
        return {"role": "assistant", **asdict(message)}
    record = {"role": "tool", "results": [result_record(result, store) for result in message.results]}
    if message.loaded_tools:
        record["loaded_tools"] = [asdict(definition) for definition in message.loaded_tools]
    return record


def validate_tool_arguments(arguments: object) -> dict:
    """Require a JSON object that can round-trip without non-finite values."""
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be a JSON object.")
    json.dumps(arguments, allow_nan=False)
    return arguments
