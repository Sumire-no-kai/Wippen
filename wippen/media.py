"""Shared attachment validation and request-local position tracking for adapters."""

from base64 import b64encode
from hashlib import sha256

from .attachments import ContentBlock, ImageBlock, MediaBlock, PdfBlock, TextBlock
from .messages import ModelError, ToolResult, UserMessage, omitted_tool_media
from .presets import InputCapabilities, STANDARD_IMAGE_TYPES


class PdfExtractionRequired(ModelError):
    """Direct PDF input is unsupported. Local extraction needs the user's consent."""


INLINE_INPUTS = InputCapabilities(
    image_media_types=STANDARD_IMAGE_TYPES, pdf_mode="inline",
    tool_image_media_types=STANDARD_IMAGE_TYPES, tool_pdf=True,
)


def inline_url(block: MediaBlock) -> str:
    return f"data:{block.media_type};base64,{b64encode(block.data).decode('ascii')}"


def pdf_name(block: PdfBlock) -> str:
    return block.name or f"attachment-{sha256(block.data).hexdigest()}.pdf"


class SessionMedia:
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
                raise PdfExtractionRequired("This endpoint cannot accept the PDF directly. Supply its text or switch models.")
            if isinstance(block, ImageBlock) and block.media_type not in caps.image_media_types:
                raise ModelError(f"Remove the {block.media_type} attachment or switch to a model that accepts it.")

    def _accepts_tool_media(self, block: MediaBlock) -> bool:
        caps = self.input_capabilities
        if caps is None:
            return self.allow_unknown_tool_media
        return caps.tool_pdf if isinstance(block, PdfBlock) else block.media_type in caps.tool_image_media_types

    def normalize_tool_result(self, result: ToolResult) -> ToolResult:
        """Normalize before logging so the conversation and the archive agree."""
        blocks = tuple(
            omitted_tool_media(block) if isinstance(block, (ImageBlock, PdfBlock)) and not self._accepts_tool_media(block)
            else block for block in result.content_blocks
        )
        if blocks == result.content_blocks:
            return result
        return ToolResult.from_blocks(result.call_id, blocks, is_error=True)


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
        if self.session.normalize_tool_result(result) != result:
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
