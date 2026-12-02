"""Stream a compatible Chat Completions request through the shared loop."""

import json
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from io import BytesIO

import openai
import httpx2

from ..core.attachments import ContentBlock, ImageBlock, TextBlock
from ..core.context import DEFAULT_OUTPUT_TOKENS, PreparedTurn
from .retries import http_retry, transport_retry
from .media import SessionMedia, WireMedia, inline_url, pdf_name
from .media_rejection import classify_media_rejection
from ..core.messages import (
    FINAL_TURN, AssistantMessage, ContextWindowError, Conversation, ModelError,
    ModelReply, NativeContent, ToolCall, ToolMessage, ToolResult, UserMessage, validate_tool_arguments,
)
from .presets import CHAT_PRESETS
from ..tools.tool_loading import ToolLoading
from ..core.tool_registry import ToolDefinition
from ..tools.file_tools import DEFAULT_TOOL_DEFINITIONS

REQUEST_OPTIONS = {
    "max_tokens": DEFAULT_OUTPUT_TOKENS, "stream": True, "stream_options": {"include_usage": True},
}


@dataclass
class _CallFragments:
    """Accumulate the native ID, function name and JSON argument fragments by index."""

    id: str | None = None
    names: list[str] = field(default_factory=list)
    arguments: list[str] = field(default_factory=list)

    def add(self, delta) -> None:
        """Require stable call identity while the provider streams the arguments."""
        if delta.type not in (None, "function"):
            raise ModelError("Chat Completions returned an unsupported tool call type.")
        if delta.id is not None:
            if not isinstance(delta.id, str) or (self.id is not None and self.id != delta.id):
                raise ModelError("Chat Completions changed a streamed tool call ID.")
            self.id = delta.id
        if delta.function is not None:
            if delta.function.name is not None:
                if not isinstance(delta.function.name, str):
                    raise ModelError("Chat Completions returned an invalid function name.")
                self.names.append(delta.function.name)
            if delta.function.arguments is not None:
                if not isinstance(delta.function.arguments, str):
                    raise ModelError("Chat Completions returned invalid argument fragments.")
                self.arguments.append(delta.function.arguments)

    def finish(self) -> tuple[ToolCall, dict]:
        """Validate the complete call while saving the original argument string for replay."""
        name = "".join(self.names)
        if not self.id or not self.id.strip() or not name.strip():
            raise ModelError("Chat Completions finished with an incomplete tool call.")
        arguments = "".join(self.arguments)
        try:
            # An empty string is how some servers stream a call without
            # parameters; the Anthropic adapter treats an empty input the same way.
            parsed = validate_tool_arguments(json.loads(arguments or "{}"))
        except (ValueError, RecursionError):
            # A complete call still owns its ID. The registry rejects non-object
            # arguments before approval or execution and returns a paired error.
            parsed = None
        return ToolCall(self.id, name, parsed), {
            "id": self.id, "type": "function", "function": {"name": name, "arguments": arguments},
        }


KIMI_INLINE_MODELS = {"kimi-k3.1-pro", "kimi-k3"}


class ChatCompletionsSession(SessionMedia):
    """Encode native chat messages without retaining an adapter-owned history."""

    def encode_part(self, block: ContentBlock) -> dict:
        if isinstance(block, TextBlock):
            return {"type": "text", "text": block.text}
        if isinstance(block, ImageBlock):
            return {"type": "image_url", "image_url": {"url": inline_url(block)}}
        return {"type": "file", "file": {"file_data": inline_url(block), "filename": pdf_name(block)}}

    def __init__(
        self, client: openai.OpenAI, model: str, system: str,
        output_tokens: int = DEFAULT_OUTPUT_TOKENS, *,
        tools: Sequence[ToolDefinition] = DEFAULT_TOOL_DEFINITIONS,
        final_turn_prompt: str = FINAL_TURN, request_options: dict | None = None,
    ):
        """Keep the client, model, stable instructions and output reservation."""
        endpoint = str(getattr(client, "base_url", "")).rstrip("/")
        preset = next((p for p in CHAT_PRESETS.values() if endpoint == p.base_url), None)
        if endpoint == CHAT_PRESETS["deepseek"].base_url + "/v1":
            preset = CHAT_PRESETS["deepseek"]
        super().__init__(preset.input_capabilities(model) if preset else None)
        self._client = client
        self._model = model
        self._system = system
        self._output_tokens = output_tokens
        self._final_turn_prompt = final_turn_prompt
        self._request_options = REQUEST_OPTIONS | (request_options or {})
        # Only the documented Kimi endpoint and exact models accept a
        # tools-only system message. Compatible proxies can differ.
        self.tool_loading = ToolLoading(
            tools, enabled=model in KIMI_INLINE_MODELS
            and str(getattr(client, "base_url", "")).rstrip("/") == CHAT_PRESETS["kimi"].base_url,
        )
        self.tools = tuple(_encode_tool(tool) for tool in self.tool_loading.startup_tools)

    def validate_input(self, message: UserMessage) -> None:
        super().validate_input(message)
        self._validate_dimensions([part for part in message.content_blocks if isinstance(part, ImageBlock)])

    def validate_media_window(self, conversation: Conversation) -> None:
        """Count user and tool images across the exact history about to be sent."""
        if not self.input_capabilities or not self.input_capabilities.image_edge_limits:
            return
        self._validate_dimensions(_window_images(conversation))

    def _validate_dimensions(self, images: list[ImageBlock]) -> None:
        edge = self._max_image_edge(len(images))
        if edge is not None and any(_image_edge(block) > edge for block in images):
            raise ModelError(f"This request allows at most {edge} pixels per image edge. Resize or remove the image.")

    def _max_image_edge(self, count: int) -> int | None:
        if self.input_capabilities is None:
            return None
        return min((edge for threshold, edge in self.input_capabilities.image_edge_limits if count >= threshold),
                   default=None)

    def normalize_tool_result(self, result: ToolResult) -> ToolResult:
        return self._normalize_result(result, ())

    def normalize_tool_result_in_window(
        self, result: ToolResult, conversation: Conversation, earlier_results: Sequence[ToolResult],
    ) -> ToolResult:
        """Keep committed images intact if a new tool image would lower their allowed edge."""
        caps = self.input_capabilities
        if not caps or not caps.image_edge_limits or not any(isinstance(p, ImageBlock) for p in result.content_blocks):
            return self.normalize_tool_result(result)
        committed = _window_images(conversation)
        for earlier in earlier_results:
            committed.extend(part for part in earlier.content_blocks if isinstance(part, ImageBlock))
        return self._normalize_result(result, committed)

    def _normalize_result(self, result: ToolResult, committed: Sequence[ImageBlock]) -> ToolResult:
        result = super().normalize_tool_result(result)
        if not self.input_capabilities or not self.input_capabilities.image_edge_limits:
            return result
        count = len(committed)
        largest = max((_image_edge(part) for part in committed), default=0)
        blocks = []
        for part in result.content_blocks:
            if isinstance(part, ImageBlock):
                edge = self._max_image_edge(count + 1)
                try:
                    size = _image_edge(part)
                    if edge is not None and max(size, largest) > edge:
                        # Keep earlier parts in order. Adding this part could make
                        # an already accepted image exceed the tighter request bound.
                        raise ModelError(f"Including this image would exceed the {edge}-pixel edge limit.")
                except ModelError as exc:
                    blocks.append(TextBlock(f"[Attachment omitted: {exc}]"))
                    continue
                largest = max(largest, size)
                count += 1
            blocks.append(part)
        if tuple(blocks) == result.content_blocks:
            return result
        return ToolResult.from_blocks(result.call_id, tuple(blocks), is_error=True)

    def prepare_handoff(self, conversation: Conversation):
        return self.prepare(conversation, allow_tools=False, final_turn_note=False)

    def prepare(self, conversation: Conversation, *, allow_tools: bool, final_turn_note: bool = True) -> PreparedTurn[ModelReply]:
        """Bind one chat request, which has no portable token count or compaction endpoint."""
        self.validate_media_window(conversation)
        media = WireMedia(self)
        messages = _encode_messages(conversation, self._system, media, inline_tools=self.tool_loading.active)
        if not allow_tools and final_turn_note:
            messages.append({"role": "user", "content": self._final_turn_prompt})
        request = {
            "stream": True, "stream_options": self._request_options["stream_options"],
            "model": self._model, "max_tokens": self._output_tokens,
            "messages": messages, "tools": list(self.tools), "tool_choice": "auto" if allow_tools else "none",
        }
        return PreparedTurn(
            self._output_tokens, None, partial(self._send, request, media),
            send_at_limit=lambda limit, mark, show: self._send(request | {"max_tokens": limit}, media, mark, show),
        )

    def _send(
        self, request: dict, media: WireMedia, on_output: Callable[[], None], on_text: Callable[[str], None],
    ) -> ModelReply:
        """Read one terminal choice and its usage trailer before exposing tool calls."""
        content: list[str] = []
        reasoning: list[str] = []
        refusals: list[str] = []
        fragments: dict[int, _CallFragments] = {}
        finish_reason = None
        usage = None
        service_tier = None
        try:
            with self._client.chat.completions.create(**request) as stream:
                for chunk in stream:
                    if chunk.service_tier is not None:
                        service_tier = chunk.service_tier
                    if not chunk.choices:
                        if finish_reason is not None and chunk.usage is not None:
                            usage = chunk.usage.to_dict()
                        continue
                    if len(chunk.choices) != 1 or chunk.choices[0].index != 0 or finish_reason is not None:
                        raise ModelError("Chat Completions returned an unexpected choice.")
                    choice = chunk.choices[0]
                    delta = choice.delta
                    if delta is not None:
                        if delta.content:
                            if not isinstance(delta.content, str):
                                raise ModelError("Chat Completions returned invalid text.")
                            content.append(delta.content)
                            on_text(delta.content)
                        thought = getattr(delta, "reasoning_content", None)
                        if thought is not None:
                            if not isinstance(thought, str):
                                raise ModelError("Chat Completions returned invalid reasoning content.")
                            reasoning.append(thought)
                            on_output()
                        if delta.refusal:
                            refusals.append(delta.refusal)
                            on_output()
                        for call in delta.tool_calls or ():
                            if type(call.index) is not int or call.index < 0:
                                raise ModelError("Chat Completions returned an invalid tool call index.")
                            fragments.setdefault(call.index, _CallFragments()).add(call)
                            on_output()
                    finish_reason = choice.finish_reason
                    if finish_reason is not None and chunk.usage is not None:
                        usage = chunk.usage.to_dict()
        except openai.APIStatusError as exc:
            retry = http_retry(exc.status_code, exc.response.headers)
            if retry is not None:
                raise retry from exc
            if exc.code == "context_length_exceeded":
                raise ContextWindowError(f"Chat Completions generation rejected the input context length (HTTP {exc.status_code}).").rejected_http() from exc
            rejection = classify_media_rejection(exc, request, media.locations)
            raise (rejection or ModelError(f"Chat Completions returned HTTP {exc.status_code}.")).rejected_http() from exc
        except (httpx2.TimeoutException, httpx2.NetworkError, httpx2.RemoteProtocolError) as exc:
            raise transport_retry(timeout=isinstance(exc, httpx2.TimeoutException)) from exc
        except openai.APIConnectionError as exc:
            raise transport_retry(timeout=isinstance(exc, openai.APITimeoutError)) from exc
        except openai.APIError as exc:
            raise ModelError(f"Chat Completions request failed ({type(exc).__name__}).") from exc
        except (TypeError, ValueError) as exc:
            raise ModelError("Chat Completions returned an invalid stream.") from exc

        if finish_reason is None:
            raise transport_retry(timeout=False, message="Chat Completions stream ended without a finish reason.")
        text = "".join(content)
        native = {"role": "assistant", "content": text if content else None}
        if reasoning:
            native["reasoning_content"] = "".join(reasoning)
        if refusals:
            native["refusal"] = "".join(refusals)
        tokens = usage.get("total_tokens") if usage is not None else None
        if type(tokens) is not int or tokens < 0:
            tokens = None
        calls: tuple[ToolCall, ...] = ()
        detail = None
        if finish_reason == "tool_calls" and not refusals:
            try:
                indices = sorted(fragments)
                if indices != list(range(len(indices))):
                    raise ModelError("Chat Completions returned a gap in the tool call batch.")
                pairs = [fragments[index].finish() for index in indices]
                calls = tuple(call for call, _ in pairs)
                if not calls or len({call.id for call in calls}) != len(calls):
                    raise ModelError("Chat Completions returned an invalid set of tool call IDs.")
                native["tool_calls"] = [wire for _, wire in pairs]
            except (ModelError, ValueError):
                calls = ()
                stop, detail = "error", "invalid_function_calls"
            else:
                stop = "tool_use"
        elif refusals or finish_reason == "content_filter":
            stop = "refusal"
        elif finish_reason == "stop" and not fragments:
            stop = "end_turn"
        elif finish_reason == "length":
            stop = "max_tokens"
        else:
            stop, detail = "error", "unexpected_finish_reason"
        return ModelReply(
            AssistantMessage(text, calls, NativeContent("chat-completions", (native,))),
            stop, finish_reason, usage, tokens, provider_detail=detail, service_tier=service_tier,
            input_tokens=usage.get("prompt_tokens") if usage is not None else None,
        )


def _window_images(conversation: Conversation) -> list[ImageBlock]:
    images = []
    for message in conversation.messages:
        if isinstance(message, UserMessage):
            images.extend(part for part in message.content_blocks if isinstance(part, ImageBlock))
        elif isinstance(message, ToolMessage):
            for result in message.results:
                images.extend(part for part in result.content_blocks if isinstance(part, ImageBlock))
    return images


def _image_edge(block: ImageBlock) -> int:
    # Inspect headers without decoding the pixels. DeepSeek checks the actual
    # format, so restrict the parsers and check the declared MIME as well.
    # Pillow loads only when an image needs measuring, so text-only Chat
    # sessions do not import it.
    from PIL import Image

    try:
        with Image.open(BytesIO(block.data), formats=("PNG", "JPEG", "GIF", "WEBP")) as image:
            if Image.MIME[image.format] != block.media_type:
                raise ModelError("The declared image type does not match its contents.")
            return max(image.size)
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ModelError("The image dimensions could not be read safely. Remove or replace the image.") from exc


def _encode_tool(tool: ToolDefinition) -> dict:
    """Use the same function definition at startup and in Kimi's appended messages."""
    return {"type": "function", "function": {
        "name": tool.name, "description": tool.description, "parameters": deepcopy(tool.parameters),
    }}


def _encode_messages(conversation: Conversation, system: str, media: WireMedia, *, inline_tools: bool = False) -> list[dict]:
    """Replay the native assistant message and pair every tool result by call ID."""
    if conversation.checkpoint is not None:
        raise ModelError("Chat Completions cannot replay a native compaction checkpoint.")
    messages = [{"role": "system", "content": system}]
    if conversation.restored_tools:
        if not inline_tools:
            raise ModelError("This Chat Completions session cannot replay inline tool definitions.")
        messages.append({"role": "system", "tools": [_encode_tool(tool) for tool in conversation.restored_tools]})
    for index, message in enumerate(conversation.messages):
        if isinstance(message, AssistantMessage):
            if message.native is None:
                raise ModelError("Chat Completions assistant message is missing its native item.")
            messages.extend(message.native.for_protocol("chat-completions"))
        elif isinstance(message, ToolMessage):
            messages.extend({
                "role": "tool", "tool_call_id": result.call_id, "content": media.tool(result, index),
            } for result in message.results)
            if message.loaded_tools:
                if not inline_tools:
                    raise ModelError("This Chat Completions session cannot replay inline tool definitions.")
                messages.append({"role": "system", "tools": [_encode_tool(tool) for tool in message.loaded_tools]})
        else:
            messages.append({"role": "user", "content": media.user(message, index)})
    return messages
