"""Stateless Gemini Interactions adapter for text and client-side tools.

Wire formats checked on 2026-12-01 against https://aistudio.google.com/docs/streaming
and https://aistudio.google.com/api-reference/interactions-api.
"""

import json
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial

import httpx2

from .context import DEFAULT_OUTPUT_TOKENS, PreparedTurn
from .messages import (
    FINAL_TURN, AssistantMessage, ContextWindowError, Conversation, ModelError, ModelReply,
    NativeContent, ToolCall, ToolMessage, UserMessage, validate_tool_arguments,
)
from .tool_loading import ToolLoading
from .tools import DEFAULT_TOOL_DEFINITIONS, ToolDefinition

REQUEST_OPTIONS = {"store": False, "stream": True}


class GeminiSession:
    """Prepare each request from the active window, including all prior native steps."""

    def __init__(
        self, client: httpx2.Client, model: str, system: str, output_tokens: int = DEFAULT_OUTPUT_TOKENS,
        *, tools: Sequence[ToolDefinition] = DEFAULT_TOOL_DEFINITIONS,
    ):
        self._client = client
        self._model = model
        self._system = system
        self._output_tokens = output_tokens
        self.tool_loading = ToolLoading(tools, enabled=False)
        self.tools = tuple({
            "type": "function", "name": tool.name, "description": tool.description,
            "parameters": deepcopy(tool.parameters),
        } for tool in tools)

    def prepare(self, conversation: Conversation, *, allow_tools: bool) -> PreparedTurn[ModelReply]:
        """Bind a single request. Gemini has no exact count endpoint for native step history."""
        if conversation.checkpoint is not None or conversation.restored_tools:
            raise ModelError("Gemini cannot replay a compaction checkpoint.")
        steps = []
        for message in conversation.messages:
            if isinstance(message, UserMessage):
                steps.append(_user_input(message.text))
            elif isinstance(message, ToolMessage):
                if message.loaded_tools:
                    raise ModelError("Gemini cannot replay inline tool definitions.")
                steps.extend({
                    "type": "function_result", "call_id": result.call_id,
                    "result": result.text, "is_error": result.is_error,
                } for result in message.results)
            else:
                if message.native is None:
                    raise ModelError("Gemini assistant message is missing its native steps.")
                steps.extend(message.native.for_protocol("gemini"))
        if not allow_tools:
            steps.append(_user_input(FINAL_TURN))
        request = {
            **REQUEST_OPTIONS, "model": self._model, "system_instruction": self._system,
            "input": steps, "tools": self.tools,
            "generation_config": {
                "max_output_tokens": self._output_tokens, "tool_choice": "auto" if allow_tools else "none",
            },
        }
        return PreparedTurn(self._output_tokens, None, partial(self._send, request))

    def _send(self, request: dict, on_output: Callable[[], None], on_text: Callable[[str], None]) -> ModelReply:
        """Read through the terminal event before making a tool call available to the loop."""
        steps: dict[int, _Step] = {}
        try:
            with self._client.stream(
                "POST", "interactions", json=request, headers={"Accept": "text/event-stream"}, follow_redirects=False,
            ) as response:
                if not response.is_success:
                    response.read()
                    try:
                        body = response.json()
                    except ValueError:
                        body = None
                    error = body.get("error") if isinstance(body, dict) else None
                    raise _provider_error(error, response.status_code)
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
                        raise _provider_error(payload.get("error"))
                    if kind == "interaction.completed":
                        return _finish(steps, payload.get("interaction"))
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
                        elif item["type"] == "function_call":
                            on_output()
                    elif index not in steps or steps[index].closed:
                        raise ModelError("Gemini returned data outside an open step.")
                    elif kind == "step.delta":
                        steps[index].add(payload.get("delta"), on_output, on_text)
                    elif kind == "step.stop":
                        steps[index].finish()
                    else:
                        raise ModelError("Gemini returned an unsupported stream event.")
        except httpx2.HTTPError as exc:
            raise ModelError(f"Gemini request failed ({type(exc).__name__}).") from exc
        raise ModelError("Gemini stream ended before the completion event.")


def _user_input(text: str) -> dict:
    return {"type": "user_input", "content": [{"type": "text", "text": text}]}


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
                summary.append(content)
                on_output()
            case _:
                raise ModelError("Gemini returned an unsupported delta for this step.")

    def finish(self) -> None:
        """Convert the stream representation into the step the next request must replay."""
        item = self.item
        if item["type"] == "function_call":
            if not all(isinstance(item.get(key), str) and item[key].strip() for key in ("id", "name")):
                raise ModelError("Gemini returned a function call without a valid ID or name.")
            try:
                args = item.get("arguments")
                if self.fragments:
                    if args not in (None, {}):
                        raise ValueError("Conflicting initial and streamed arguments.")
                    args = json.loads("".join(self.fragments))
                item["arguments"] = validate_tool_arguments(args)
            except ValueError as exc:
                raise ModelError("Gemini returned invalid function call arguments.") from exc
        elif item["type"] == "model_output":
            content = item.setdefault("content", [])
            if self.fragments:
                content.append({"type": "text", "text": "".join(self.fragments)})
        elif not isinstance(item.get("signature"), str) or not item["signature"]:
            raise ModelError("Gemini returned an unsigned thought step.")
        self.closed = True


def _output_content(item: dict) -> list[dict]:
    """Validate any text delivered immediately with a model_output step."""
    content = item.get("content", [])
    if not isinstance(content, list) or any(
        not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str)
        for part in content
    ):
        raise ModelError("Gemini returned unsupported output content.")
    return content


def _finish(steps: dict[int, _Step], interaction: object) -> ModelReply:
    """Expose complete ordered steps and the provider's reported metering exactly once."""
    if not isinstance(interaction, dict) or not isinstance(interaction.get("status"), str):
        raise ModelError("Gemini completion has no terminal status.")
    if sorted(steps) != list(range(len(steps))) or not all(step.closed for step in steps.values()):
        raise ModelError("Gemini completed with missing or unfinished steps.")
    items = tuple(steps[index].item for index in range(len(steps)))
    calls = tuple(
        ToolCall(item["id"], item["name"], item["arguments"]) for item in items if item["type"] == "function_call"
    )
    if len({call.id for call in calls}) != len(calls):
        raise ModelError("Gemini returned duplicate function call IDs.")
    text = "".join(part["text"] for item in items if item["type"] == "model_output" for part in item["content"])
    status = interaction["status"]
    if any(item.get("error") for item in items) or interaction.get("errors"):
        stop = "error"
    elif status == "requires_action" and calls:
        stop = "tool_use"
    elif status == "completed" and not calls:
        stop = "end_turn"
    elif status in {"incomplete", "requires_continuation"}:
        stop = "incomplete"
    elif status == "cancelled":
        stop = "cancelled"
    else:
        stop = "error"
    usage = interaction.get("usage")
    if usage is not None and not isinstance(usage, dict):
        raise ModelError("Gemini returned an invalid usage record.")
    tokens = usage.get("total_tokens") if usage is not None else None
    return ModelReply(
        AssistantMessage(text, calls, NativeContent("gemini", items)), stop, status, usage,
        tokens if type(tokens) is int and tokens >= 0 else None,
        service_tier=interaction.get("service_tier"),
    )


def _provider_error(error: object, status: int | None = None) -> ModelError:
    """Identify input-size refusals without writing the provider's echoed request into the log."""
    if isinstance(error, dict):
        code = str(error.get("code", "")).lower()
        detail = str(error.get("message", "")).lower()
        if status in (None, 400, 413) and (
            code in {"context_length_exceeded", "context_window_exceeded"}
            or ("input token count" in detail and ("exceed" in detail or "only supports up to" in detail))
        ):
            return ContextWindowError("Gemini rejected the input context length.")
    if status is not None:
        return ModelError(f"Gemini returned HTTP {status}.")
    return ModelError("Gemini returned an error in the interaction stream.")
