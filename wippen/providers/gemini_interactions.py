"""Stateless Gemini Interactions adapter for ordered media, text and client-side tools.

Wire formats checked on 2026-12-01 against https://aistudio.google.com/docs/streaming
and https://aistudio.google.com/api-reference/interactions-api.
"""

import json
import logging
import re
from base64 import b64encode
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial

import httpx2

from ..core.attachments import ContentBlock, ImageBlock, TextBlock
from ..core.context import DEFAULT_OUTPUT_TOKENS, PreparedTurn
from .retries import StreamUsage, http_retry, stream_retry, transport_retry
from .media import SessionMedia, WireMedia
from .presets import InputCapabilities
from ..core.messages import (
    FINAL_TURN, AssistantMessage, ContextWindowError, Conversation, ModelError, ModelReply,
    NativeContent, RetryableModelError, ToolCall, ToolMessage, UserMessage, validate_tool_arguments,
)
from ..tools.tool_loading import ToolLoading
from ..core.tool_registry import ToolDefinition
from ..tools.file_tools import DEFAULT_TOOL_DEFINITIONS

REQUEST_OPTIONS = {"store": False, "stream": True}
# The lowest `thinking_level` each model documents. Models that do not think by
# default, or that are not listed, are left at their default.
# https://ai.google.dev/gemini-api/docs/thinking#thinking-levels (checked 2026-12-08)
LOWEST_THINKING_LEVELS = {
    "gemini-4-carbon": "low", "gemini-4-argon": "low", "gemini-4-neon": "low", "gemini-4-hydrogen": "low",
    "gemini-3.8-flash": "low", "gemini-3.6-flash": "minimal", "gemini-3.5-flash-lite": "minimal",
    "gemini-3.1-pro-preview": "low", "gemini-3.1-flash-lite": "minimal", "gemini-3.1-flash-lite-image": "minimal",
    "gemini-3-flash-preview": "minimal", "gemini-3-pro-preview": "low", "gemini-robotics-er-2-preview": "minimal",
}
_LOG = logging.getLogger(__name__)


# Checked 2026-12-02. Use the conservative 20 MB inline request allowance pending a live check.
# https://aistudio.google.com/docs/image-understanding#pass-image-data-inline
# https://aistudio.google.com/docs/file-input-methods#method-comparison
# The function-result route has a narrower image MIME list.
# https://aistudio.google.com/docs/image-understanding#supported-formats
# https://aistudio.google.com/docs/function-calling#multimodal
_TOOL_IMAGES = frozenset({"image/png", "image/jpeg", "image/webp"})
_FLASH_INPUTS = InputCapabilities(
    image_media_types=_TOOL_IMAGES | {"image/heic", "image/heif"}, pdf_mode="inline",
    tool_image_media_types=_TOOL_IMAGES, tool_pdf=True, image_request_bytes=20_000_000, max_images=3600,
)


class GeminiSession(SessionMedia):
    """Prepare each request from the active window, including all prior native steps."""

    native_tool_errors = True

    def encode_part(self, block: ContentBlock) -> dict:
        if isinstance(block, TextBlock):
            return {"type": "text", "text": block.text}
        return {
            "type": "image" if isinstance(block, ImageBlock) else "document",
            "mime_type": block.media_type, "data": b64encode(block.data).decode("ascii"),
        }

    def __init__(
        self, client: httpx2.Client, model: str, system: str, output_tokens: int = DEFAULT_OUTPUT_TOKENS,
        *, tools: Sequence[ToolDefinition] = DEFAULT_TOOL_DEFINITIONS, final_turn_prompt: str = FINAL_TURN,
        request_options: dict | None = None,
    ):
        endpoint = str(client.base_url).rstrip("/")
        official_flash = endpoint == "https://generativelanguage.googleapis.com/v1beta" and model == "gemini-3.8-flash"
        super().__init__(_FLASH_INPUTS if official_flash else None)
        self._client = client
        self._model = model
        self._system = system
        self._output_tokens = output_tokens
        self._final_turn_prompt = final_turn_prompt
        generation = (request_options or {}).get("generation_config", {})
        self._thinking_config = {"thinking_level": generation["thinking_level"]} if "thinking_level" in generation else {}
        self.tool_loading = ToolLoading(tools, enabled=False)
        self.tools = tuple({
            "type": "function", "name": tool.name, "description": tool.description,
            "parameters": deepcopy(tool.parameters),
        } for tool in tools)

    def prepare_handoff(self, conversation: Conversation):
        return self.prepare(conversation, allow_tools=False, final_turn_note=False)

    def prepare(self, conversation: Conversation, *, allow_tools: bool, final_turn_note: bool = True) -> PreparedTurn[ModelReply]:
        """Bind a single request. Gemini has no exact count endpoint for native step history."""
        if conversation.checkpoint is not None or conversation.restored_tools:
            raise ModelError("Gemini cannot replay a compaction checkpoint.")
        self.validate_media_window(conversation)
        steps = []
        call_names: dict[str, str] = {}
        media = WireMedia(self)
        for index, message in enumerate(conversation.messages):
            if isinstance(message, UserMessage):
                steps.append(_user_input(media.user(message, index)))
                call_names.clear()
            elif isinstance(message, ToolMessage):
                if message.loaded_tools:
                    raise ModelError("Gemini cannot replay inline tool definitions.")
                for result in message.results:
                    # Gemini matches on both the name and ID. v1 replay
                    # already preserves the original call in the assistant message.
                    name = call_names.pop(result.call_id, None)
                    if not name:
                        raise ModelError("Gemini tool result has no matching function call.")
                    steps.append({
                        "type": "function_result", "call_id": result.call_id, "name": name,
                        "result": media.tool(result, index), "is_error": result.is_error,
                    })
            else:
                if message.native is None:
                    raise ModelError("Gemini assistant message is missing its native steps.")
                steps.extend(message.native.for_protocol("gemini"))
                call_names = {call.id: call.name for call in message.calls}
        if not allow_tools and final_turn_note:
            steps.append(_user_input(self._final_turn_prompt))
        request = {
            **REQUEST_OPTIONS, "model": self._model, "system_instruction": self._system,
            "input": steps, "tools": self.tools,
            "generation_config": {
                "max_output_tokens": self._output_tokens, "tool_choice": "auto" if allow_tools else "none",
                **self._thinking_config,
            },
        }
        if not self.tools:
            # A request without tools leaves out `tools` and the tool choice.
            # Both are optional in the Interactions reference
            # (https://ai.google.dev/api/interactions-api, checked 2026-12-08).
            # Requests with tools are unchanged.
            del request["tools"], request["generation_config"]["tool_choice"]
        return PreparedTurn(
            self._output_tokens, None, partial(self._send, request),
            send_at_limit=lambda limit, mark, show: self._send(
                request | {"generation_config": request["generation_config"] | {"max_output_tokens": limit}},
                mark, show,
            ),
        )

    def _send(self, request: dict, on_output: Callable[[], None], on_text: Callable[[str], None]) -> ModelReply:
        """Read through the terminal event before making a tool call available to the loop."""
        steps: dict[int, _Step] = {}
        try:
            with self._client.stream(
                "POST", "interactions", json=request, headers={"Accept": "text/event-stream"}, follow_redirects=False,
            ) as response:
                if not response.is_success:
                    retry = http_retry(response.status_code, response.headers)
                    if retry is not None:
                        raise retry
                    response.read()
                    try:
                        body = response.json()
                    except ValueError:
                        body = None
                    error = body.get("error") if isinstance(body, dict) else None
                    raise _provider_error(error, response.status_code).rejected_http()
                for event in httpx2.EventSource(response):
                    if event.data == "[DONE]":
                        break
                    try:
                        payload = event.json()
                        # Reject non-finite JSON before saving opaque steps or billing data.
                        json.dumps(payload, allow_nan=False)
                    except ValueError as exc:
                        raise ModelError("Gemini returned invalid event JSON.") from exc
                    if not isinstance(payload, dict):
                        raise ModelError("Gemini returned an invalid stream event.")
                    kind = payload.get("event_type")
                    if kind in ("interaction.created", "interaction.status_update"):
                        continue
                    if kind == "error":
                        error = _provider_error(payload.get("error"))
                        if isinstance(error, RetryableModelError):
                            error.provisional_output = _provisional(steps)
                        raise error
                    if kind == "interaction.completed":
                        interaction = payload.get("interaction")
                        try:
                            if isinstance(interaction, dict) and interaction.get("status") == "failed" and interaction.get("error"):
                                raise _provider_error(interaction["error"])
                            return _finish(steps, interaction)
                        except ModelError as exc:
                            usage = interaction.get("usage") if isinstance(interaction, dict) else None
                            if isinstance(usage, dict):
                                exc.reported_usage = StreamUsage(usage, usage.get("total_tokens"))
                            exc.refused_calls = _refused_calls(steps)
                            raise
                    if kind not in ("step.start", "step.delta", "step.stop"):
                        _LOG.debug("Skipping unknown Gemini stream event: %r", _error_code(kind))
                        continue
                    index = payload.get("index")
                    if type(index) is not int or index < 0:
                        raise ModelError("Gemini returned an invalid step index.")
                    if kind == "step.start":
                        item = payload.get("step")
                        if index in steps or not isinstance(item, dict) or item.get("type") not in (
                            "model_output", "thought", "function_call",
                        ):
                            raise ModelError("Gemini returned an unsupported or repeated step.")
                        steps[index] = _Step(item)
                        if item["type"] == "model_output":
                            for part in _output_content(item):
                                on_text(part["text"])
                        else:
                            on_output()
                    elif index not in steps or steps[index].closed:
                        raise ModelError("Gemini returned data outside an open step.")
                    elif kind == "step.delta":
                        steps[index].add(payload.get("delta"), on_output, on_text)
                    else:
                        # Decode at completion, when we know whether truncation is expected.
                        steps[index].closed = True
        except (httpx2.TimeoutException, httpx2.NetworkError, httpx2.RemoteProtocolError) as exc:
            raise transport_retry(exc, timeout=isinstance(exc, httpx2.TimeoutException),
                                  provisional_output=_provisional(steps)) from exc
        except httpx2.HTTPError as exc:
            raise ModelError(f"Gemini request failed ({type(exc).__name__}).") from exc
        raise transport_retry(timeout=False, message="Gemini stream ended before the completion event.",
                              provisional_output=_provisional(steps))


def _user_input(content: str | list[dict]) -> dict:
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    return {"type": "user_input", "content": content}


@dataclass
class _Step:
    """Assemble deltas by step index so simultaneous calls never share argument fragments."""

    item: dict
    fragments: list[str] = field(default_factory=list)
    closed: bool = False

    def add(self, delta: object, on_output: Callable[[], None], on_text: Callable[[str], None]) -> None:
        if not isinstance(delta, dict):
            raise ModelError("Gemini returned an invalid step delta.")
        match self.item["type"], delta.get("type"):
            case "model_output", "text":
                text = delta.get("text")
                if not isinstance(text, str):
                    raise ModelError("Gemini returned an invalid text delta.")
                self.fragments.append(text)
                on_text(text)
            case "function_call", "arguments_delta":
                fragment = delta.get("arguments")
                if not isinstance(fragment, str):
                    raise ModelError("Gemini returned an invalid arguments delta.")
                self.fragments.append(fragment)
                on_output()
            case "thought", "thought_signature":
                signature = delta.get("signature")
                if not isinstance(signature, str) or not signature or self.item.get("signature"):
                    raise ModelError("Gemini returned an invalid or repeated thought signature.")
                self.item["signature"] = signature
                on_output()
            case "thought", "thought_summary":
                content = delta.get("content")
                summary = self.item.setdefault("summary", [])
                if not isinstance(content, dict) or not isinstance(summary, list):
                    raise ModelError("Gemini returned an invalid thought summary.")
                _append_text(summary, content)
                on_output()
            case _:
                raise ModelError("Gemini returned an unsupported delta for this step.")

    def finish(self, *, incomplete: bool) -> bool:
        """Assemble the replay item. Omit incomplete calls and unsigned partial thoughts."""
        item = self.item
        if item["type"] == "function_call":
            try:
                if not all(isinstance(item.get(key), str) and item[key].strip() for key in ("id", "name")):
                    raise ValueError("Missing function ID or name.")
                args = item.get("arguments")
                if self.fragments:
                    if args not in (None, {}):
                        raise ValueError("Conflicting initial and streamed arguments.")
                    args = json.loads("".join(self.fragments))
                # An open call with empty initial arguments may still be waiting for its first delta.
                if incomplete and not self.closed and not self.fragments and args == {}:
                    return False
                item["arguments"] = validate_tool_arguments(args)
            except ValueError as exc:
                if incomplete:
                    return False
                raise ModelError("Gemini returned an invalid function call ID, name or arguments.") from exc
        elif item["type"] == "model_output":
            content = item.setdefault("content", [])
            if self.fragments:
                _append_text(content, {"type": "text", "text": "".join(self.fragments)})
        elif not isinstance(item.get("signature"), str) or not item["signature"]:
            if incomplete:
                return False
            raise ModelError("Gemini returned an unsigned thought step.")
        return True


def _append_text(parts: list[dict], part: dict) -> None:
    """Join plain text chunks while preserving content parts with extra metadata."""
    if (parts and isinstance(parts[-1], dict) and parts[-1].keys() == part.keys() == {"type", "text"}
            and parts[-1]["type"] == part["type"] == "text"
            and isinstance(parts[-1]["text"], str) and isinstance(part["text"], str)):
        parts[-1]["text"] += part["text"]
    else:
        parts.append(part)


def _output_content(item: dict) -> list[dict]:
    """Validate any text delivered immediately with a model_output step."""
    content = item.get("content", [])
    if not isinstance(content, list) or any(
        not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str)
        for part in content
    ):
        raise ModelError("Gemini returned unsupported output content.")
    return content


def _refused_calls(steps: dict[int, _Step]) -> tuple[tuple[str, str], ...]:
    return tuple(
        (step.item.get("name"), "".join(step.fragments) or json.dumps(step.item.get("arguments")))
        for _, step in sorted(steps.items())
        if step.item["type"] == "function_call" and isinstance(step.item.get("name"), str)
    )


def _finish(steps: dict[int, _Step], interaction: object) -> ModelReply:
    """Expose complete ordered steps and the provider's reported metering exactly once."""
    if not isinstance(interaction, dict) or not isinstance(interaction.get("status"), str):
        raise ModelError("Gemini completion has no terminal status.")
    status = interaction["status"]
    incomplete = status in {"incomplete", "requires_continuation"}
    allow_partial = incomplete or status in {"cancelled", "failed"}
    if sorted(steps) != list(range(len(steps))) or (not allow_partial and not all(step.closed for step in steps.values())):
        raise ModelError("Gemini completed with missing or unfinished steps.")
    items = tuple(steps[index].item for index in range(len(steps))
                  if steps[index].finish(incomplete=allow_partial))
    calls = tuple(
        ToolCall(item["id"], item["name"], item["arguments"]) for item in items if item["type"] == "function_call"
    )
    if len({call.id for call in calls}) != len(calls):
        raise ModelError("Gemini returned duplicate function call IDs.")
    text = "".join(part["text"] for item in items if item["type"] == "model_output" for part in item["content"])
    if status == "requires_action" and calls:
        stop = "tool_use"
    elif status == "completed" and not calls:
        stop = "end_turn"
    elif incomplete:
        stop = "incomplete"
    else:
        stop = "error"
    usage = interaction.get("usage")
    if usage is not None and not isinstance(usage, dict):
        raise ModelError("Gemini returned an invalid usage record.")
    tokens = usage.get("total_tokens") if usage is not None else None
    tier = _error_code(interaction.get("service_tier"))
    return ModelReply(
        AssistantMessage(text, calls, NativeContent("gemini", items)), stop, status, usage,
        tokens if type(tokens) is int and tokens >= 0 else None,
        service_tier=tier,
        # None of this partial batch runs. Keep the original order across
        # complete and omitted calls, even when only the former can replay.
        refused_calls=_refused_calls(steps) if len(items) != len(steps) else (),
        input_tokens=usage.get("total_input_tokens") if usage is not None else None,
    )


def _provisional(steps: dict[int, _Step]) -> bool:
    """Whether the stream held only thoughts and unfinished calls, which can be replayed."""
    return all(step.item["type"] != "model_output" for step in steps.values())


def _error_code(value: object) -> str | None:
    """Keep bounded identifiers in diagnostics, without echoed request content."""
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", value) else None


def _provider_error(error: object, status: int | None = None) -> ModelError:
    """Classify explicit size diagnostics and keep provider codes separate from echoed content."""
    code = None
    detail = ""
    if isinstance(error, dict):
        code = _error_code(error.get("code")) or _error_code(error.get("status"))
        message = error.get("message")
        detail = message.lower() if isinstance(message, str) else ""
    if status is None and (retry := stream_retry(code.lower() if code else None)) is not None:
        return retry
    diagnostic = f" ({code})" if code else ""
    # The live HTTP validation envelope uses invalid_request (PR #68).
    # The exact message for oversized input still needs live confirmation.
    if status in (None, 400, 413) and ("input token count" in detail or "input context" in detail) and (
        "exceed" in detail or "too long" in detail or "only supports up to" in detail
    ):
        operation = "generation stream" if status is None else "generation"
        http = "" if status is None else f" (HTTP {status})"
        return ContextWindowError(f"Gemini {operation} rejected the input context length{http}.")
    if status is not None:
        return ModelError(f"Gemini returned HTTP {status}{diagnostic}.")
    return ModelError(f"Gemini returned an error in the interaction stream{diagnostic}.")
