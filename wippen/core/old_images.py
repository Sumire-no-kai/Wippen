"""Collect candidates and apply an explicit old-image decision to a managed window."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from hashlib import sha256

from .attachments import ContentBlock, ImageBlock, TextBlock, text_projection
from .messages import Conversation, ToolMessage, UserMessage

PLACEHOLDER = "[Image omitted from this context.]"


@dataclass(frozen=True)
class ImagePosition:
    """Zero-based indexes in the original conversation, plus a tool result's call ID."""

    message_index: int
    block_index: int
    call_id: str | None = None


@dataclass(frozen=True)
class OldImage:
    """The selection rule receives metadata without loading or modifying archive blobs."""

    position: ImagePosition
    size_bytes: int
    media_type: str


def select_old_images(
    images: Sequence[OldImage], *, cut: int, input_tokens: int | None, allowed_input: int,
) -> tuple[ImagePosition, ...]:
    """Choose additional substitutions for the retained suffix of a local handoff.

    Positions use the original window's message and block indexes. Only
    images at or after the cut can be substituted. Earlier images are already
    outside the retained suffix. An empty tuple clears no retained images.
    The current input count can be unknown. The allowed input is the usable budget.
    """
    # TODO: The author decides which old images to clear.
    raise NotImplementedError


def old_images(conversation: Conversation) -> tuple[OldImage, ...]:
    """Enumerate core-owned media before compaction in its original replay order."""
    images = []
    for index, message in enumerate(conversation.messages):
        if isinstance(message, UserMessage):
            contents = ((None, message.content_blocks),)
        elif isinstance(message, ToolMessage):
            contents = tuple((item.call_id, item.content_blocks) for item in message.results)
        else:
            continue
        images.extend(
            OldImage(ImagePosition(index, block_index, call_id), len(block.data), block.media_type)
            for call_id, blocks in contents for block_index, block in enumerate(blocks)
            if isinstance(block, ImageBlock)
        )
    return tuple(images)


def replace_in_managed_window(
    original: Conversation, window: Conversation, selected: Sequence[ImagePosition],
) -> tuple[Conversation, tuple[dict, ...]]:
    """Replace retained blocks in a new local window and record each source location."""
    if not selected or window.checkpoint is not None:
        return window, ()
    selected = set(selected)
    source_indexes = {id(message): index for index, message in enumerate(original.messages)}
    audit = []

    def substitute(blocks: tuple[ContentBlock, ...], index: int, call_id: str | None) -> tuple[ContentBlock, ...]:
        updated = list(blocks)
        for block_index, block in enumerate(blocks):
            if isinstance(block, ImageBlock) and ImagePosition(index, block_index, call_id) in selected:
                updated[block_index] = TextBlock(PLACEHOLDER)
                record = {
                    "target": "window", "message_index": index, "block_index": block_index,
                    "sha256": sha256(block.data).hexdigest(), "replacement": {"type": "text", "text": PLACEHOLDER},
                }
                if call_id is not None:
                    record["call_id"] = call_id
                audit.append(record)
        return tuple(updated)

    messages = []
    for message in window.messages:
        index = source_indexes.get(id(message))
        if index is not None and isinstance(message, UserMessage):
            data = substitute(message.content_blocks, index, None)
            message = replace(message, text=text_projection(data), content_blocks=data) if data != message.content_blocks else message
        elif index is not None and isinstance(message, ToolMessage):
            results = []
            for result in message.results:
                blocks = substitute(result.content_blocks, index, result.call_id)
                results.append(replace(result, text=text_projection(blocks), content_blocks=blocks)
                               if blocks != result.content_blocks else result)
            message = replace(message, results=tuple(results))
        messages.append(message)
    return (replace(window, messages=tuple(messages)), tuple(audit)) if audit else (window, ())
