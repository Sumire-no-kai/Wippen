"""Attachment capability checks, tool fallback, and ordered protocol content parts."""

from base64 import b64encode
from hashlib import sha256

from .attachments import ContentBlock, ImageBlock, MediaBlock, PdfBlock, TextBlock
from .messages import ModelError, ProtocolName, ToolResult, UserMessage
from .presets import CHAT_PRESETS, STANDARD_IMAGE_TYPES, InputCapabilities


class PdfExtractionRequired(ModelError):
    """Direct PDF input is unsupported. Text extraction requires the user's consent."""


# Checked 2026-12-01. Source links for user and tool parts are in the adapter
# encoding table in docs/session-format.md. Match exact URLs and model IDs so
# an OpenAI-compatible origin cannot inherit the official model's capabilities.
_NATIVE_INPUTS = InputCapabilities(
    image_media_types=STANDARD_IMAGE_TYPES, pdf_mode="inline",
    tool_image_media_types=STANDARD_IMAGE_TYPES, tool_pdf=True,
)
_NATIVE_ENDPOINTS = {
    ("anthropic", "https://api.anthropic.com", "claude-haiku-5-5"),
    ("openai", "https://api.openai.com/v1", "gpt-6.2-sol"),
}


def _capabilities(protocol: ProtocolName, endpoint: str, model: str) -> InputCapabilities | None:
    endpoint = endpoint.rstrip("/")
    if (protocol, endpoint, model) in _NATIVE_ENDPOINTS:
        return _NATIVE_INPUTS
    if protocol == "chat-completions":
        for preset in CHAT_PRESETS.values():
            if endpoint == preset.base_url or (preset is CHAT_PRESETS["deepseek"] and endpoint == preset.base_url + "/v1"):
                return preset.input_capabilities(model)
    return None


def _omitted(block: MediaBlock) -> TextBlock:
    return TextBlock(f"[Attachment omitted: {block.media_type} is unsupported in tool results on this endpoint.]")


def replace_tool_media(result: ToolResult, block_index: int) -> ToolResult:
    """Replace the definitively refused part without repeating the tool or losing its siblings."""
    blocks = list(result.content_blocks)
    if not 0 <= block_index < len(blocks) or not isinstance(blocks[block_index], (ImageBlock, PdfBlock)):
        raise ModelError("The refused part does not identify an attachment in this tool result.")
    blocks[block_index] = _omitted(blocks[block_index])
    return ToolResult.from_blocks(result.call_id, tuple(blocks), is_error=True)


class SessionMedia:
    """User input checks and tool-result normalization for one endpoint and model."""

    def __init__(self, protocol: ProtocolName, endpoint: str, model: str):
        self.media_protocol = protocol
        self.input_capabilities = _capabilities(protocol, endpoint, model)

    def validate_input(self, message: UserMessage) -> None:
        caps = self.input_capabilities
        if caps is None:
            return
        for block in message.content_blocks:
            if isinstance(block, PdfBlock) and caps.pdf_mode != "inline":
                raise PdfExtractionRequired("Remove the PDF, switch models, or allow local text extraction.")
            if isinstance(block, ImageBlock) and block.media_type not in caps.image_media_types:
                raise ModelError(f"Remove the {block.media_type} attachment or switch to a model that accepts it.")

    def _accepts_tool_media(self, block: MediaBlock) -> bool:
        caps = self.input_capabilities
        if caps is None:
            # Messages and Responses both define image and file outputs. The
            # generic Chat tool role has no such contract.
            return self.media_protocol != "chat-completions"
        return caps.tool_pdf if isinstance(block, PdfBlock) else block.media_type in caps.tool_image_media_types

    def normalize_tool_result(self, result: ToolResult) -> ToolResult:
        """Run before the result is logged so the conversation and JSONL agree."""
        if not result.content_blocks:
            return result
        blocks = tuple(
            _omitted(block) if isinstance(block, (ImageBlock, PdfBlock)) and not self._accepts_tool_media(block) else block
            for block in result.content_blocks
        )
        if blocks == result.content_blocks:
            return result
        return ToolResult.from_blocks(result.call_id, blocks, is_error=True)


class WireMedia:
    """Encode one request and remember the conversation location of each transmitted attachment."""

    def __init__(self, session: SessionMedia):
        self.session = session
        self.locations: dict[int, tuple[int, int, str | None]] = {}

    def http_error(self, exc: Exception, request: dict, fallback: str) -> ModelError:
        if not self.locations:
            return ModelError(fallback)
        # Keep the standalone fake CLI and ordinary text-only runs independent
        # of other providers' SDK imports.
        from .media_rejection import classify_media_rejection

        return classify_media_rejection(exc, request, self.locations) or ModelError(fallback)

    def user(self, message: UserMessage, index: int) -> str | list[dict]:
        self.session.validate_input(message)
        if not message.content_blocks:
            return message.text
        return [self._part(block, index, n, None) for n, block in enumerate(message.content_blocks)]

    def tool(self, result: ToolResult, index: int) -> str | list[dict]:
        native_errors = self.session.media_protocol == "anthropic"
        if not result.content_blocks:
            return result.text if native_errors else result.as_text()
        if self.session.normalize_tool_result(result) != result:
            raise ModelError("Committed tool attachments are incompatible with this endpoint.")
        parts = []
        wrap_error = result.is_error and not native_errors
        if wrap_error:
            parts.append(self._text(result.as_text()))
        for n, block in enumerate(result.content_blocks):
            if not (wrap_error and isinstance(block, TextBlock)):
                parts.append(self._part(block, index, n, result.call_id))
        return parts

    def _text(self, text: str) -> dict:
        kind = "input_text" if self.session.media_protocol == "openai" else "text"
        return {"type": kind, "text": text}

    def _part(self, block: ContentBlock, message_index: int, block_index: int, call_id: str | None) -> dict:
        if isinstance(block, TextBlock):
            return self._text(block.text)
        data = b64encode(block.data).decode("ascii")
        protocol = self.session.media_protocol
        if protocol == "anthropic":
            part = {
                "type": "image" if isinstance(block, ImageBlock) else "document",
                "source": {"type": "base64", "media_type": block.media_type, "data": data},
            }
        else:
            url = f"data:{block.media_type};base64,{data}"
            if isinstance(block, ImageBlock):
                part = ({"type": "input_image", "image_url": url} if protocol == "openai"
                        else {"type": "image_url", "image_url": {"url": url}})
            else:
                name = block.name or f"attachment-{sha256(block.data).hexdigest()}.pdf"
                file = {"file_data": url, "filename": name}
                part = {"type": "input_file", **file} if protocol == "openai" else {"type": "file", "file": file}
        # Hold locations only for this prepared request. Earlier checkpoints
        # and provider-owned replay items never become candidates for rollback.
        self.locations[id(part)] = (message_index, block_index, call_id)
        return part
