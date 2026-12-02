"""Shared attachment validation and request-local position tracking for adapters."""

from base64 import b64encode
from collections.abc import Sequence
from dataclasses import replace
from hashlib import sha256

from ..core.attachments import ContentBlock, ImageBlock, MediaBlock, PdfBlock, TextBlock, text_projection
from ..core.loop import ModelSession
from ..core.messages import Conversation, ModelError, ToolResult, UserMessage, omitted_tool_media
from ..tools.attachments import (
    ATTACHMENT_LIMIT, MIN_BUDGET_IMAGE_EDGE, encoded_image_bytes, image_size, shrink_image, window_images,
)
from .presets import InputCapabilities, STANDARD_IMAGE_TYPES


INLINE_INPUTS = InputCapabilities(
    image_media_types=STANDARD_IMAGE_TYPES, pdf_mode="inline",
    tool_image_media_types=STANDARD_IMAGE_TYPES, tool_pdf=True,
)


# 2026-12-02. The first-party API caps base64 data at 10 MB per image.
# Its lower many-image limit varies by platform; 3000 is the documented safe edge.
# https://platform.claude.com/docs/en/build-with-claude/vision#request-limits
MESSAGES_INPUTS = replace(
    INLINE_INPUTS, image_edge_limits=((1, 8000), (21, 3000)), image_bytes=7_500_000,
    image_request_bytes=128_000_000, max_images=600,
)
# 2026-12-02. Patch-based families have a 30,000-patch rejection limit
# after model-specific resizing. The configured gpt-6.2-sol's sizing rule
# is unverified, so there is no local edge or patch limit for that model.
# https://developers.openai.com/api/docs/guides/images-vision#image-input-requirements
RESPONSES_INPUTS = replace(INLINE_INPUTS, image_request_bytes=512_000_000, max_images=1500)


def inline_url(block: MediaBlock) -> str:
    return f"data:{block.media_type};base64,{b64encode(block.data).decode('ascii')}"


def pdf_name(block: PdfBlock) -> str:
    return block.name or f"attachment-{sha256(block.data).hexdigest()}.pdf"


class SessionMedia(ModelSession):
    """Each adapter supplies its verified capabilities and its wire encoder."""

    native_tool_errors = False
    allow_unknown_tool_media = False

    def __init__(self, capabilities: InputCapabilities | None):
        self.input_capabilities = capabilities

    def encode_part(self, block: ContentBlock) -> dict:
        raise NotImplementedError

    def validate_input(self, message: UserMessage) -> None:
        caps = self.input_capabilities
        if caps is None:
            return
        for block in message.content_blocks:
            if isinstance(block, PdfBlock) and caps.pdf_mode != "inline":
                raise ModelError("This endpoint cannot accept the PDF directly. Supply its text or switch to a model with native PDF support.")
            if isinstance(block, ImageBlock) and block.media_type not in caps.image_media_types:
                raise ModelError(f"Remove the {block.media_type} attachment or switch to a model that accepts it.")

        self._validate_images([block for block in message.content_blocks if isinstance(block, ImageBlock)], caps)

    def _accepts_tool_media(self, block: MediaBlock) -> bool:
        caps = self.input_capabilities
        if caps is None:
            return self.allow_unknown_tool_media
        return caps.tool_pdf if isinstance(block, PdfBlock) else block.media_type in caps.tool_image_media_types

    def validate_media_window(self, conversation: Conversation) -> None:
        caps = self.input_capabilities
        if caps is not None:
            self._validate_images(window_images(conversation), caps)

    @staticmethod
    def _validate_images(images: list[ImageBlock], caps: InputCapabilities) -> None:
        count = len(images)
        if caps.max_images is not None and count > caps.max_images:
            raise ModelError(f"This endpoint accepts at most {caps.max_images} images in one request.")
        if caps.image_request_bytes is not None and encoded_image_bytes(images) > caps.image_request_bytes:
            raise ModelError("The images in this request exceed its inline size limit.")
        if caps.image_bytes is not None and any(len(image.data) > caps.image_bytes for image in images):
            raise ModelError("An image exceeds the endpoint's per-image byte limit.")
        edge = caps.image_edge_limit(count)
        if edge is not None:
            for image in images:
                width, height = image_size(image)
                if max(width, height) > edge:
                    raise ModelError(f"This request allows at most {edge} pixels per image edge.")

    def normalize_tool_result(self, result: ToolResult) -> ToolResult:
        return self._normalize_result(result, [])

    def normalize_tool_result_in_window(
        self, result: ToolResult, conversation: Conversation, earlier_results: Sequence[ToolResult],
    ) -> ToolResult:
        """Budget new tool media against the unchanged prefix and earlier results."""
        if not any(isinstance(part, ImageBlock) for part in result.content_blocks):
            return self.normalize_tool_result(result)
        committed = window_images(conversation)
        for earlier in earlier_results:
            committed.extend(part for part in earlier.content_blocks if isinstance(part, ImageBlock))
        return self._normalize_result(result, committed)

    def _normalize_result(self, result: ToolResult, committed: list[ImageBlock]) -> ToolResult:
        caps = self.input_capabilities
        # Both images in a new result can be resized before either is committed.
        # Pick their edge together so the first cannot make the second invalid.
        planned = len(committed) + sum(
            isinstance(part, ImageBlock) and self._accepts_tool_media(part) for part in result.content_blocks
        )
        if caps is not None and caps.max_images is not None:
            planned = min(planned, caps.max_images)
        crop_edge = caps.image_edge_limit(planned) if caps is not None else None
        short = None
        if caps is not None and crop_edge is None and caps.preferred_image_size is not None:
            crop_edge, short = caps.preferred_image_size
        blocks = []
        rejected = False
        used_image_bytes = encoded_image_bytes(committed) if caps is not None and caps.image_request_bytes is not None else 0
        for part in result.content_blocks:
            if isinstance(part, (ImageBlock, PdfBlock)) and not self._accepts_tool_media(part):
                part = omitted_tool_media(part)
                rejected = True
            elif isinstance(part, ImageBlock) and caps is not None:
                try:
                    count = len(committed) + 1
                    if caps.max_images is not None and count > caps.max_images:
                        raise ModelError(f"This request accepts at most {caps.max_images} images.")
                    edge = caps.image_edge_limit(count)
                    max_bytes = caps.image_bytes
                    min_budget_edge = 1
                    if caps.image_request_bytes is not None:
                        remaining = 3 * ((caps.image_request_bytes - used_image_bytes) // 4)
                        if remaining < min(ATTACHMENT_LIMIT, max_bytes or ATTACHMENT_LIMIT):
                            max_bytes = remaining
                            min_budget_edge = MIN_BUDGET_IMAGE_EDGE
                    if crop_edge is not None or (max_bytes is not None and len(part.data) > max_bytes):
                        part = shrink_image(
                            part, crop_edge, max_bytes=max_bytes, short_edge=short, min_budget_edge=min_budget_edge,
                        )
                    # Crossing a many-image threshold must never invalidate a
                    # previously admitted image.
                    previous_edge = caps.image_edge_limit(count - 1)
                    if committed and edge is not None and (previous_edge is None or edge < previous_edge):
                        self._validate_images([*committed, part], caps)
                    committed.append(part)
                    used_image_bytes += encoded_image_bytes([part])
                except ModelError as exc:
                    part = TextBlock(f"[Attachment omitted: {exc}]")
                    rejected = True
            blocks.append(part)
        blocks = tuple(blocks)
        if blocks == result.content_blocks:
            return result
        return replace(result, text=text_projection(blocks), content_blocks=blocks, is_error=result.is_error or rejected)


class WireMedia:
    """Track the exact transmitted objects for one prepared request, excluding opaque replay items."""

    def __init__(self, session: SessionMedia):
        self.session = session
        self.locations: dict[int, tuple[int, int, str | None]] = {}

    def user(self, message: UserMessage, index: int) -> str | list[dict]:
        self.session.validate_input(message)
        if not message.content_blocks:
            return message.text
        return [self._part(block, index, n, None) for n, block in enumerate(message.content_blocks)]

    def tool(self, result: ToolResult, index: int) -> str | list[dict]:
        if not result.content_blocks:
            return result.text if self.session.native_tool_errors else result.as_text()
        if any(isinstance(block, (ImageBlock, PdfBlock)) and not self.session._accepts_tool_media(block)
               for block in result.content_blocks):
            raise ModelError("Committed tool attachments are incompatible with this endpoint.")
        wrap_error = result.is_error and not self.session.native_tool_errors
        parts = [self.session.encode_part(TextBlock(result.as_text()))] if wrap_error else []
        for n, block in enumerate(result.content_blocks):
            if not (wrap_error and isinstance(block, TextBlock)):
                parts.append(self._part(block, index, n, result.call_id))
        return parts

    def _part(self, block: ContentBlock, index: int, n: int, call_id: str | None) -> dict:
        part = self.session.encode_part(block)
        if not isinstance(block, TextBlock):
            self.locations[id(part)] = index, n, call_id
        return part
