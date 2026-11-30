"""Anthropic Messages adapter for the first read-only run."""

import json
from collections.abc import Callable, Sequence
from functools import partial

import anthropic

from .context import DEFAULT_OUTPUT_TOKENS, CompactedTurn, InputCount, PreparedTurn
from .loop import FINAL_TURN, ModelError, ModelReply, ToolCall, ToolResult
from .workspace import READ_FILE_DESCRIPTION, READ_FILE_NAME, READ_FILE_PARAMETERS

READ_FILE = {
    "name": READ_FILE_NAME,
    "description": READ_FILE_DESCRIPTION,
    "input_schema": READ_FILE_PARAMETERS,
}
REQUEST_OPTIONS = {"max_tokens": DEFAULT_OUTPUT_TOKENS}
CLEAR_BETA = "context-management-2025-06-27"
COMPACTION_BETA = "compact-2026-09-04"


class AnthropicSession:
    """Keep Anthropic content blocks in their original order for replay."""

    def __init__(
        self, client: anthropic.Anthropic, model: str, system: str, task: str,
        output_tokens: int = DEFAULT_OUTPUT_TOKENS, *,
        clear_old_at: int | None = None, prompt_cache: bool = False,
    ):
        """Seed history with the task and fix the system prompt for the session."""
        self._client = client
        self._model = model
        self._system = system
        self._messages = [{"role": "user", "content": task}]
        self._output_tokens = output_tokens
        self._task = task
        self._clear_old_at = clear_old_at
        self._prompt_cache = prompt_cache

    def prepare(
        self,
        results: Sequence[ToolResult],
        *,
        allow_tools: bool,
    ) -> PreparedTurn[ModelReply]:
        """Append new input and keep the same request fields for counting and sending."""
        messages = self._messages.copy()
        if results:
            messages.append({
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": result.call_id,
                        "content": result.text,
                        "is_error": result.is_error,
                    }
                    for result in results
                ],
            })
        if not allow_tools:
            messages.append({"role": "system", "content": FINAL_TURN})

        request = {
            "model": self._model, "system": self._system, "tools": [READ_FILE],
            "tool_choice": {"type": "auto" if allow_tools else "none"}, "messages": messages,
        }
        # A signed summary must retain its beta header during both count and
        # generation. Service-side clearing preserves the original call inputs.
        if _has_summary(messages):
            request["betas"] = [COMPACTION_BETA]
        elif self._clear_old_at is not None and results:
            request["betas"] = [CLEAR_BETA]
            request["context_management"] = {"edits": [{
                "type": "clear_tool_uses_20250919",
                "trigger": {"type": "input_tokens", "value": self._clear_old_at},
                "keep": {"type": "tool_uses", "value": max(1, len(results))},
                "clear_tool_inputs": False,
            }]}
        if self._prompt_cache:
            request["cache_control"] = {"type": "ephemeral"}
        return self._prepared(request)

    def _prepared(self, request: dict) -> PreparedTurn[ModelReply]:
        """Bind all context operations to the same ordered Messages payload."""
        return PreparedTurn(
            self._output_tokens,
            partial(self._count_input, request),
            partial(self._send, request),
            partial(self._compact, request),
        )

    def _messages_api(self, request: dict):
        """Select the beta Messages resource only when the request uses a beta."""
        return self._client.beta.messages if request.get("betas") else self._client.messages

    def _count_input(self, request: dict) -> InputCount:
        """Forecast the input with the official Messages token count endpoint."""
        try:
            count = self._messages_api(request).count_tokens(**request)
            edits = getattr(count, "context_management", None)
            return InputCount(count.input_tokens, edits.original_input_tokens if edits else None)
        except anthropic.APIStatusError as exc:
            raise ModelError(f"Anthropic token count returned HTTP {exc.status_code}.") from exc
        except anthropic.APIError as exc:
            raise ModelError(f"Anthropic token count failed ({type(exc).__name__}).") from exc

    def _compact(self, request: dict) -> CompactedTurn[ModelReply]:
        """Request a signed summary at a complete tool boundary and prepare its continuation."""
        history = request["messages"]
        closing = history[-1:] if request["tool_choice"]["type"] == "none" else []
        source = history[:-1] if closing else history
        # On-demand compaction is a separate native request. The model's
        # final-turn reminder belongs only to the generation that follows.
        try:
            reply = self._client.beta.messages.create(
                model=self._model, max_tokens=DEFAULT_OUTPUT_TOKENS,
                system=self._system, tools=request["tools"], messages=source,
                betas=[COMPACTION_BETA], compaction={"type": "summarize"},
            )
        except anthropic.APIStatusError as exc:
            raise ModelError(f"Anthropic compaction returned HTTP {exc.status_code}.") from exc
        except anthropic.APIError as exc:
            raise ModelError(f"Anthropic compaction failed ({type(exc).__name__}).") from exc
        if reply.stop_reason != "compaction" or len(reply.content) != 1:
            raise ModelError("Anthropic did not return a complete signed compaction block.")
        block = reply.content[0].to_dict()
        if block.get("type") != "compaction" or not block.get("signature"):
            raise ModelError("Anthropic compaction block is missing its signature.")
        replacement = [
            {"role": "assistant", "content": [block]},
            {"role": "user", "content": (
                "Resume the original task below from the signed conversation summary. "
                "Completed tool calls described there already happened. "
                "Keep the original requirements and give the answer when the available evidence is sufficient."
                f"\n\nOriginal task:\n{self._task}"
            )},
        ]
        next_request = {key: value for key, value in request.items() if key != "context_management"}
        next_request.update(messages=[*replacement, *closing], betas=[COMPACTION_BETA])
        usage = reply.usage.to_dict()
        tokens = _usage_tokens(usage)
        for iteration in usage.get("iterations") or []:
            if iteration.get("type") == "compaction":
                tokens += _usage_tokens(iteration)
        return CompactedTurn(self._prepared(next_request), replacement, usage, tokens, reply.stop_reason)

    def _send(
        self, request: dict, on_output: Callable[[], None], on_text: Callable[[str], None],
    ) -> ModelReply:
        """Read a terminal SDK response before committing any assistant blocks."""
        tool_input_fragments: dict[int, list[str]] = {}
        try:
            with self._messages_api(request).stream(max_tokens=self._output_tokens, **request) as stream:
                for event in stream:
                    if event.type == "message_stop":
                        message = getattr(event, "message", None)
                        if message is None:
                            raise ModelError("Anthropic stream stopped before message_start.")
                        break
                    if event.type == "content_block_delta":
                        on_output()
                        if event.delta.type == "text_delta":
                            on_text(event.delta.text)
                        elif event.delta.type == "input_json_delta":
                            tool_input_fragments.setdefault(event.index, []).append(event.delta.partial_json)
                    elif event.type == "content_block_start" and event.content_block.type == "tool_use":
                        on_output()
                else:
                    raise ModelError("Anthropic stream ended before message_stop.")
        except anthropic.APIStatusError as exc:
            raise ModelError(f"Anthropic returned HTTP {exc.status_code}.") from exc
        except anthropic.APIError as exc:
            raise ModelError(f"Anthropic request failed ({type(exc).__name__}).") from exc
        except (ValueError, IndexError) as exc:
            raise ModelError("Anthropic returned an invalid message stream.") from exc

        reason = message.stop_reason
        if reason is None:
            raise ModelError("Anthropic did not report a stop reason.")
        content = [block.to_dict() for block in message.content]
        calls = []
        for index, block in enumerate(message.content):
            if block.type != "tool_use":
                continue
            arguments = block.input
            if reason == "tool_use" and index in tool_input_fragments:
                # The SDK snapshot can expose partially parsed JSON while
                # streaming. Validate the complete buffer before dispatch.
                try:
                    arguments = json.loads("".join(tool_input_fragments[index]))
                    json.dumps(arguments, allow_nan=False)
                except ValueError as exc:
                    raise ModelError("Anthropic returned incomplete or invalid tool arguments.") from exc
            calls.append(ToolCall(block.id, block.name, arguments))
        if reason == "tool_use" and (not calls or len({call.id for call in calls}) != len(calls)):
            raise ModelError("Anthropic returned an invalid set of tool call IDs.")

        # Retain signed thinking and tool blocks together with visible text.
        self._messages = [*request["messages"], {"role": "assistant", "content": content}]
        usage = message.usage
        usage_data = usage.to_dict()
        edits = getattr(message, "context_management", None)
        return ModelReply(
            text="".join(block.text for block in message.content if block.type == "text"),
            stop_reason=reason,
            provider_stop_reason=reason,
            usage=usage_data,
            tokens=_usage_tokens(usage_data),
            calls=tuple(calls),
            continuation=content,
            context_edits=edits.to_dict() if edits is not None else None,
        )


def _has_summary(messages: list[dict]) -> bool:
    """Recognize the signed summary at the start of a compacted conversation."""
    first = messages[0]
    return first["role"] == "assistant" and first["content"][0]["type"] == "compaction"


def _usage_tokens(usage: dict) -> int:
    """Count each Anthropic input category and the reported output exactly once."""
    return sum(usage.get(key) or 0 for key in (
        "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
    ))
