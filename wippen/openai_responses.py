"""Stateless OpenAI Responses adapter."""

import json
from collections.abc import Callable, Sequence
from copy import deepcopy
from functools import partial

import openai

from .context import DEFAULT_OUTPUT_TOKENS, CompactedTurn, InputCount, PreparedTurn
from .messages import (
    FINAL_TURN, AssistantMessage, Conversation, ModelError, ModelReply, NativeContent,
    ToolCall, ToolMessage, validate_tool_arguments,
)
from .tools import DEFAULT_TOOL_DEFINITIONS, READ_FILE_DEFINITION, ToolDefinition

REQUEST_OPTIONS = {
    "max_output_tokens": DEFAULT_OUTPUT_TOKENS,
    "store": False,
    "include": ["reasoning.encrypted_content"],
    "reasoning": {"effort": "medium", "context": "all_turns"},
}
TERMINAL_EVENTS = {"response.completed", "response.incomplete", "response.failed"}


class ResponsesSession:
    """Encode the loop's active conversation for stateless Responses requests."""

    def __init__(
        self, client: openai.OpenAI, model: str, system: str,
        output_tokens: int = DEFAULT_OUTPUT_TOKENS, *,
        tools: Sequence[ToolDefinition] = DEFAULT_TOOL_DEFINITIONS,
    ):
        """Save the client, model, stable instructions and output reservation."""
        self._client = client
        self._model = model
        self._system = system
        self._output_tokens = output_tokens
        self.tools = tuple(_encode_tool(tool) for tool in tools)

    def prepare(
        self,
        conversation: Conversation,
        *,
        allow_tools: bool,
    ) -> PreparedTurn[ModelReply]:
        """Prepare one stateless input array for both counting and generation."""
        items = _encode_input(conversation)
        if not allow_tools:
            items.append({"role": "developer", "content": FINAL_TURN})

        request = {
            "model": self._model, "instructions": self._system, "input": items, "tools": list(self.tools),
            "tool_choice": "auto" if allow_tools else "none", "reasoning": REQUEST_OPTIONS["reasoning"],
        }
        return self._prepared(request, conversation.task)

    def _prepared(self, request: dict, task: str | None = None) -> PreparedTurn[ModelReply]:
        """Bind count, generation, and compaction to one Responses input array."""
        return PreparedTurn(
            self._output_tokens,
            partial(self._count_input, request),
            partial(self._send, request),
            partial(self._compact, request, task) if task is not None else None,
        )

    def _count_input(self, request: dict) -> InputCount:
        """Count the prepared Responses input with server-side truncation disabled."""
        try:
            count = self._client.responses.input_tokens.count(truncation="disabled", **request)
            return InputCount(count.input_tokens)
        except openai.APIStatusError as exc:
            raise ModelError(f"OpenAI token count returned HTTP {exc.status_code}.") from exc
        except openai.APIError as exc:
            raise ModelError(f"OpenAI token count failed ({type(exc).__name__}).") from exc

    def _compact(self, request: dict, task: str) -> CompactedTurn[ModelReply]:
        """Replace the history with the complete canonical window returned by OpenAI."""
        history = request["input"]
        closing = history[-1:] if request["tool_choice"] == "none" else []
        try:
            response = self._client.responses.with_raw_response.compact(
                model=self._model, instructions=self._system,
                input=history[:-1] if closing else history,
            )
        except openai.APIStatusError as exc:
            raise ModelError(f"OpenAI compaction returned HTTP {exc.status_code}.") from exc
        except openai.APIError as exc:
            raise ModelError(f"OpenAI compaction failed ({type(exc).__name__}).") from exc
        # The canonical window can contain input_text inside retained user
        # messages. The pinned SDK models compact output as output-only items.
        # Read the native JSON so that no retained item is coerced on replay.
        try:
            body = response.http_response.json()
            # json.loads accepts NaN, Infinity and floats that overflow.
            # Reject them before using the native objects for replay or logging.
            json.dumps(body, allow_nan=False)
        except ValueError as exc:
            raise ModelError("OpenAI returned invalid compaction JSON.") from exc
        replacement = body.get("output") if isinstance(body, dict) else None
        if not isinstance(replacement, list) or not all(isinstance(item, dict) for item in replacement):
            raise ModelError("OpenAI did not return a valid compaction window.")
        if not any(item.get("type") == "compaction" and item.get("encrypted_content") for item in replacement):
            raise ModelError("OpenAI did not return a complete encrypted compaction item.")
        usage = body.get("usage")
        tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        if type(tokens) is not int or tokens < 0:
            raise ModelError("OpenAI compaction did not report valid total token usage.")
        # The standalone compact endpoint returns the entire next window.
        # Preserve its items and order, including any retained user messages.
        next_window = Conversation(task, (), NativeContent("openai", tuple(replacement)))
        return CompactedTurn(self.prepare(next_window, allow_tools=not closing), next_window, usage, tokens, "compaction")

    def _send(
        self, request: dict, on_output: Callable[[], None], on_text: Callable[[str], None],
    ) -> ModelReply:
        """Stream a terminal response and keep opaque output items for continuation."""
        try:
            with self._client.responses.create(
                stream=True, truncation="disabled", max_output_tokens=self._output_tokens,
                store=REQUEST_OPTIONS["store"], include=REQUEST_OPTIONS["include"], **request,
            ) as stream:
                for event in stream:
                    if event.type in TERMINAL_EVENTS:
                        response = event.response
                        status = event.type.removeprefix("response.")
                        break
                    if event.type == "error":
                        code = event.code
                        detail = f" ({code})" if isinstance(code, str) and len(code) <= 80 and code.isidentifier() else ""
                        raise ModelError(f"OpenAI sent an error in the response stream{detail}.")
                    if event.type == "response.output_text.delta":
                        on_text(event.delta)
                    elif event.type.endswith(".delta") or (
                        event.type == "response.output_item.added" and event.item.type == "function_call"
                    ):
                        on_output()
                else:
                    raise ModelError("OpenAI stream ended before a terminal response event.")
        except openai.APIStatusError as exc:
            raise ModelError(f"OpenAI returned HTTP {exc.status_code}.") from exc
        except openai.APIError as exc:
            raise ModelError(f"OpenAI request failed ({type(exc).__name__}).") from exc
        except ValueError as exc:
            raise ModelError("OpenAI returned an invalid response stream.") from exc

        output = [item.to_dict() for item in response.output]
        function_calls = [item for item in response.output if item.type == "function_call"]
        invalid_calls = (
            any(
                not isinstance(item.call_id, str) or not item.call_id.strip()
                or item.status not in (None, "completed")
                for item in function_calls
            )
            or len({item.call_id for item in function_calls}) != len(function_calls)
        )

        refusal = any(
            part.type == "refusal"
            for item in response.output if item.type == "message"
            for part in item.content
        )
        detail = None
        calls = () if invalid_calls else tuple(
            ToolCall(item.call_id, item.name, item.arguments) for item in function_calls
        )
        if status == "incomplete":
            detail = response.incomplete_details.reason if response.incomplete_details else None
            stop = {"max_output_tokens": "max_tokens", "content_filter": "refusal"}.get(detail, "incomplete")
        elif status == "failed":
            detail = response.error.code if response.error else None
            stop = "error"
        elif invalid_calls:
            detail = "invalid_function_calls"
            stop = "error"
            calls = ()
        elif refusal:
            stop = "refusal"
        else:
            try:
                calls = tuple(
                    ToolCall(item.call_id, item.name, validate_tool_arguments(json.loads(item.arguments)))
                    for item in function_calls
                )
            except (TypeError, ValueError) as exc:
                raise ModelError("OpenAI returned incomplete or invalid tool arguments.") from exc
            stop = "tool_use" if calls else "end_turn"

        usage = response.usage
        return ModelReply(
            message=AssistantMessage(
                response.output_text, calls, NativeContent("openai", tuple(output)),
            ),
            stop_reason=stop,
            provider_stop_reason=status,
            provider_detail=detail,
            usage=usage.to_dict() if usage is not None else None,
            tokens=usage.total_tokens if usage is not None else None,
        )


def _encode_tool(tool: ToolDefinition) -> dict:
    """Keep the original read_file schema and forward general schemas without strict mode."""
    parameters = deepcopy(tool.parameters)
    strict = tool == READ_FILE_DEFINITION
    if strict:
        # The strict schema represents omitted offset as null.
        parameters["required"] = ["path", "offset"]
    return {
        "type": "function", "name": tool.name, "description": tool.description,
        "parameters": parameters, "strict": strict,
    }


def _encode_input(conversation: Conversation) -> list[dict]:
    """Replay native output items and encode new user input and tool results."""
    checkpoint = conversation.checkpoint
    items = list(checkpoint.for_protocol("openai")) if checkpoint is not None else []
    for message in conversation.messages:
        if isinstance(message, AssistantMessage):
            if message.native is None:
                raise ModelError("Responses assistant message is missing its native items.")
            items.extend(message.native.for_protocol("openai"))
        elif isinstance(message, ToolMessage):
            items.extend({
                "type": "function_call_output", "call_id": result.call_id, "output": result.as_text(),
            } for result in message.results)
        elif message.kind == "final_turn":
            # Same encoding as the note `prepare` appends to the last request.
            items.append({"role": "developer", "content": message.text})
        else:
            items.append({"role": "user", "content": message.text})
    return items
