"""Stateless OpenAI Responses adapter."""

import json
import re
from collections.abc import Callable, Sequence
from copy import deepcopy
from functools import partial

import openai
import httpx2

from ..core.attachments import ContentBlock, ImageBlock, TextBlock
from ..core.context import DEFAULT_OUTPUT_TOKENS, CompactedTurn, InputCount, PreparedTurn
from .retries import TRANSIENT_STREAM_CODES, http_retry, stream_retry, transport_retry
from .media import RESPONSES_INPUTS, SessionMedia, WireMedia, inline_url, pdf_name
from .media_rejection import classify_media_rejection
from ..core.messages import (
    FINAL_TURN, AssistantMessage, CompactionError, ContextWindowError, Conversation, ModelError, ModelReply, NativeContent,
    ToolCall, ToolMessage, UserMessage, validate_tool_arguments,
)
from ..tools.tool_loading import ToolLoading
from ..core.tool_registry import ToolDefinition
from ..tools.file_tools import DEFAULT_TOOL_DEFINITIONS, READ_FILE_DEFINITION

REQUEST_OPTIONS = {
    "max_output_tokens": DEFAULT_OUTPUT_TOKENS,
    "store": False,
    "include": ["reasoning.encrypted_content"],
    "reasoning": {"effort": "medium", "context": "all_turns"},
}
INLINE_TOOL_MODELS = {"gpt-6.2-sol"}
TERMINAL_EVENTS = {"response.completed", "response.incomplete", "response.failed"}
STREAM_EOF = "OpenAI stream ended before a terminal response event."
# Generation that no one has seen and no tool has acted on.
PROVISIONAL_ITEMS = frozenset({"reasoning", "function_call"})
PROVISIONAL_EVENTS = frozenset({
    "response.reasoning_text.delta", "response.reasoning_text.done",
    "response.reasoning_summary_part.added", "response.reasoning_summary_part.done",
    "response.reasoning_summary_text.delta", "response.reasoning_summary_text.done",
    "response.function_call_arguments.delta", "response.function_call_arguments.done",
})
PERMANENT_ERRORS = frozenset({
    "invalid_request_error", "invalid_request", "authentication_error", "permission_denied",
    "insufficient_quota", "billing_hard_limit_reached", "context_length_exceeded", "model_not_found",
    "content_policy_violation", "content_filter", "invalid_api_key",
})


def _stream_label(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and (value in PERMANENT_ERRORS or value in TRANSIENT_STREAM_CODES):
        return value
    return "unknown"


def _next_phase(phase: str, event: object) -> str:
    """Track whether everything generated so far could still be replayed.

    An event that carries no output, including a type this SDK does not know,
    leaves the phase alone. A delta or an item of another kind ends it.
    """
    kind = event.type
    if phase not in {"before_output", "provisional"}:
        return phase
    if kind in PROVISIONAL_EVENTS:
        return "provisional"
    if kind in {"response.output_item.added", "response.output_item.done"}:
        return "provisional" if getattr(event.item, "type", None) in PROVISIONAL_ITEMS else "other"
    return "other" if kind.endswith(".delta") or kind.startswith("response.content_part.") else phase


def _stream_error(code: object, kind: object, request_id: str | None, phase: str, local_only: bool) -> ModelError:
    """Handle flat events and SDK-intercepted envelopes without copying untrusted error text."""
    code, kind = _stream_label(code), _stream_label(kind)
    # A specific code (including an unknown one) takes precedence over a broad type.
    label = code or kind or "unknown"
    retry = stream_retry(label)
    error: ModelError
    if label == "context_length_exceeded" and local_only and phase == "before_output":
        error = ContextWindowError("OpenAI generation stream exceeded the model's input context window.")
    elif (retry is not None and kind not in PERMANENT_ERRORS
          and local_only and phase in {"before_output", "provisional"}):
        retry.provisional_output = phase == "provisional"
        error = retry
    else:
        error = ModelError(f"OpenAI sent an error in the response stream ({label}).")
    error.stream_error = {"code": code, "type": kind, "phase": phase, "visible_text": phase == "visible"}
    if request_id and re.fullmatch(r"req_[0-9a-fA-F]{32}", request_id):
        error.stream_error["request_id"] = request_id
    return error


class ResponsesSession(SessionMedia):
    """Encode the loop's active conversation for stateless Responses requests."""

    allow_unknown_tool_media = True

    def encode_part(self, block: ContentBlock) -> dict:
        if isinstance(block, TextBlock):
            return {"type": "input_text", "text": block.text}
        if isinstance(block, ImageBlock):
            # Responses documents auto as the default. The pinned SDK requires an explicit detail.
            return {"type": "input_image", "image_url": inline_url(block), "detail": "auto"}
        return {"type": "input_file", "file_data": inline_url(block), "filename": pdf_name(block)}

    def __init__(
        self, client: openai.OpenAI, model: str, system: str,
        output_tokens: int = DEFAULT_OUTPUT_TOKENS, *,
        tools: Sequence[ToolDefinition] = DEFAULT_TOOL_DEFINITIONS,
        final_turn_prompt: str = FINAL_TURN, request_options: dict | None = None,
    ):
        """Save the client, model, stable instructions and output reservation."""
        endpoint = str(getattr(client, "base_url", "")).rstrip("/")
        super().__init__(RESPONSES_INPUTS if endpoint == "https://api.openai.com/v1" and model == "gpt-6.2-sol" else None)
        self._client = client
        self._model = model
        self._system = system
        self._output_tokens = output_tokens
        self._final_turn_prompt = final_turn_prompt
        self._request_options = REQUEST_OPTIONS | (request_options or {})
        self.tool_loading = ToolLoading(
            tools, enabled=model in INLINE_TOOL_MODELS
            and str(getattr(client, "base_url", "")).rstrip("/") == "https://api.openai.com/v1",
        )
        self.tools = tuple(_encode_tool(tool) for tool in self.tool_loading.startup_tools)

    def checkpoint_user_texts(self, conversation: Conversation) -> tuple[str, ...]:
        if conversation.checkpoint is None:
            return ()
        texts = []
        for item in conversation.checkpoint.items:
            if item.get("role") != "user":
                continue
            content = item.get("content", ())
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, (list, tuple)):
                texts.append("".join(part["text"] for part in content
                                     if isinstance(part, dict) and part.get("type") == "input_text"
                                     and isinstance(part.get("text"), str)))
        return tuple(texts)

    def maskable_suffix(self, conversation: Conversation) -> int | None:
        if conversation.checkpoint is None:
            return None
        # The returned compacted window is opaque. Within the appended
        # messages, do not edit a prefix a retained reasoning item follows.
        for index, message in reversed(tuple(enumerate(conversation.messages))):
            if isinstance(message, AssistantMessage) and message.native and any(
                item.get("type") == "reasoning" for item in message.native.items
            ):
                return index + 1
        return 0

    def prepare_handoff(self, conversation: Conversation):
        return self.prepare(conversation, allow_tools=False, final_turn_note=False)

    def prepare(
        self,
        conversation: Conversation,
        *,
        allow_tools: bool,
        final_turn_note: bool = True,
    ) -> PreparedTurn[ModelReply]:
        """Prepare one stateless input array for both counting and generation."""
        self.validate_media_window(conversation)
        media = WireMedia(self)
        items = _encode_input(conversation, media, inline_tools=self.tool_loading.active)
        if not allow_tools and final_turn_note:
            items.append({"role": "developer", "content": self._final_turn_prompt})

        request = {
            "model": self._model, "input": items, "tools": list(self.tools),
            "tool_choice": "auto" if allow_tools else "none", "reasoning": self._request_options["reasoning"],
        }
        if not self.tools and not self.tool_loading.active:
            # A request without tools leaves both fields out. Both are optional
            # in the Responses reference
            # (https://platform.openai.com/docs/api-reference/responses/create,
            # checked 2026-12-08). Requests with tools are unchanged.
            del request["tools"], request["tool_choice"]
        if self.tool_loading.active:
            # GPT-6.2 renders the top-level instructions after input. Keep
            # stable instructions before the append-only history instead.
            items.insert(0, {"role": "developer", "content": self._system})
        else:
            request["instructions"] = self._system
        return self._prepared(request, media, conversation, conversation.loaded_tool_definitions())

    def _prepared(
        self, request: dict, media: WireMedia, source: Conversation | None = None, loaded_tools: tuple[ToolDefinition, ...] = (),
    ) -> PreparedTurn[ModelReply]:
        """Bind count, generation, and compaction to one Responses input array."""
        return PreparedTurn(
            self._output_tokens,
            partial(self._count_input, request, media),
            partial(self._send, request, media),
            partial(self._compact, request, source, loaded_tools) if source is not None else None,
            send_at_limit=lambda limit, mark, show: self._send(request, media, mark, show, output_tokens=limit),
        )

    def _count_input(self, request: dict, media: WireMedia) -> InputCount:
        """Count the prepared Responses input with server-side truncation disabled."""
        try:
            count = self._client.responses.input_tokens.count(truncation="disabled", **request)
            return InputCount(count.input_tokens)
        except openai.APIStatusError as exc:
            retry = http_retry(exc.status_code, exc.response.headers, operation="token count")
            if retry is not None:
                raise retry from exc
            if exc.code == "context_length_exceeded":
                raise ContextWindowError(f"OpenAI token count exceeded the model's input context window (HTTP {exc.status_code}).").rejected_http() from exc
            rejection = classify_media_rejection(exc, request, media.locations)
            raise (rejection or ModelError(f"OpenAI token count returned HTTP {exc.status_code}.")).rejected_http() from exc
        except openai.APIConnectionError as exc:
            raise transport_retry(exc, timeout=isinstance(exc, openai.APITimeoutError)) from exc
        except openai.APIError as exc:
            raise ModelError(f"OpenAI token count failed ({type(exc).__name__}).") from exc

    def _compact(
        self, request: dict, source: Conversation, loaded_tools: tuple[ToolDefinition, ...],
    ) -> CompactedTurn[ModelReply]:
        """Replace the history with the complete canonical window returned by OpenAI."""
        history = request["input"]
        if self.tool_loading.active:
            # Pass instructions separately to the compact endpoint. The next
            # generation re-creates the same developer prefix in its own input.
            history = history[1:]
        closing = history[-1:] if request.get("tool_choice", "none") == "none" else []
        replacement, usage, tokens, tier = self._compact_items(history[:-1] if closing else history)
        # The standalone compact endpoint returns the entire next window.
        # Preserve its items and order, including any retained user messages.
        # The standalone summary omits the effect of earlier additional_tools
        # items. Re-declare them after the replacement without changing the
        # top-level tool list, and retain the definitions for later compaction.
        latest = source.latest_input()
        reminder = (UserMessage(f"Continue the latest request:\n{latest[:300]}", kind="compaction_resume"),) if latest else ()
        next_window = Conversation(
            source.task, reminder, NativeContent("openai", tuple(replacement)), restored_tools=loaded_tools,
        )
        return CompactedTurn(
            self.prepare(next_window, allow_tools=not closing), next_window, usage, tokens, "compaction",
            service_tier=tier,
        )

    def compact_window(self, conversation: Conversation, keep: int, reminder: str | None) -> CompactedTurn[ModelReply]:
        """Compact the whole window between two user inputs, for `/compact`.

        The compaction guide (checked 2026-12-01) says to pass the returned
        window into the next request as is and append new input after it. It
        does not say that earlier items may be appended after the window, so
        the endpoint chooses what it retains and `keep` is not used here.
        """
        items = _encode_input(conversation, WireMedia(self), inline_tools=self.tool_loading.active)
        replacement, usage, tokens, tier = self._compact_items(items)
        next_window = Conversation(
            conversation.task, (UserMessage(reminder, kind="compaction_resume"),) if reminder else (),
            NativeContent("openai", tuple(replacement)), restored_tools=conversation.loaded_tool_definitions(),
        )
        return CompactedTurn(
            self.prepare(next_window, allow_tools=True), next_window, usage, tokens, "compaction", service_tier=tier,
        )

    def _compact_items(self, items: list[dict]) -> tuple[list[dict], dict, int, str | None]:
        """Send items to the compact endpoint; return the native window, usage and billed tokens."""
        try:
            response = self._client.responses.with_raw_response.compact(
                model=self._model, instructions=self._system, input=items,
            )
        except openai.APIStatusError as exc:
            retry = http_retry(exc.status_code, exc.response.headers, operation="compaction")
            if retry is not None:
                raise retry from exc
            if exc.code == "context_length_exceeded":
                raise ContextWindowError(f"OpenAI compaction exceeded the model's input context window (HTTP {exc.status_code}).").rejected_http() from exc
            raise ModelError(f"OpenAI compaction returned HTTP {exc.status_code}.").rejected_http() from exc
        except openai.APIConnectionError as exc:
            raise transport_retry(exc, timeout=isinstance(exc, openai.APITimeoutError)) from exc
        except openai.APIError as exc:
            raise ModelError(f"OpenAI compaction failed ({type(exc).__name__}).") from exc
        # The canonical window can contain input_text inside retained user
        # messages. The pinned SDK models compact output as output-only items.
        # Read the native JSON so that no retained item is coerced on replay.
        try:
            body = response.http_response.json()
            usage = body.get("usage") if isinstance(body, dict) else None
            # A failure event can carry usage only if it is valid log JSON.
            json.dumps(usage, allow_nan=False)
        except ValueError as exc:
            raise ModelError("OpenAI returned invalid compaction JSON.") from exc
        if not isinstance(body, dict):
            raise ModelError("OpenAI did not return a valid compaction window.")
        tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        if type(tokens) is not int or tokens < 0:
            raise ModelError("OpenAI compaction did not report valid total token usage.")
        # A completed call can still be billable when its window cannot be used.
        tier = body.get("service_tier")
        if tier is not None and not isinstance(tier, str):
            tier = "unknown"
        try:
            # The decoder accepts nonfinite numbers; never replay or log them.
            json.dumps(body, allow_nan=False)
        except ValueError as exc:
            raise CompactionError("invalid_window", usage, tokens, service_tier=tier) from exc
        replacement = body.get("output")
        if not isinstance(replacement, list) or not all(isinstance(item, dict) for item in replacement):
            raise CompactionError("invalid_window", usage, tokens, service_tier=tier)
        if not any(item.get("type") == "compaction" and isinstance(item.get("encrypted_content"), str)
                   and item["encrypted_content"] for item in replacement):
            raise CompactionError("missing_compaction_item", usage, tokens, service_tier=tier)
        return replacement, usage, tokens, tier

    def _send(
        self, request: dict, media: WireMedia, on_output: Callable[[], None], on_text: Callable[[str], None],
        *, output_tokens: int | None = None,
    ) -> ModelReply:
        """Stream a terminal response and keep opaque output items for continuation."""
        # No local function can run until a terminal response has been decoded.
        phase = "before_output"
        local_only = all(tool.get("type") == "function" for tool in request.get("tools", ()))
        request_id = None
        stream = None
        try:
            with self._client.responses.create(
                stream=True, truncation="disabled", max_output_tokens=output_tokens or self._output_tokens,
                store=False, include=self._request_options["include"], **request,
            ) as stream:
                request_id = stream.response.headers.get("x-request-id")
                for event in stream:
                    if event.type in TERMINAL_EVENTS:
                        response = event.response
                        code = _stream_label(getattr(getattr(response, "error", None), "code", None))
                        # A terminal failure can include billable usage or output. Preserve it
                        # through the normal reply path and never replay a failed tool call.
                        if (event.type == "response.failed" and code in TRANSIENT_STREAM_CODES
                                and response.usage is None and not response.output):
                            raise _stream_error(code, None, request_id, phase, local_only)
                        status = event.type.removeprefix("response.")
                        break
                    if event.type == "error":
                        raise _stream_error(getattr(event, "code", None), None, request_id, phase, local_only)
                    phase = _next_phase(phase, event)
                    if event.type == "response.output_text.delta":
                        if event.delta:
                            phase = "visible"
                        on_text(event.delta)
                    elif event.type.endswith(".delta") or event.type == "response.output_item.added":
                        on_output()
                else:
                    if not local_only or phase not in {"before_output", "provisional"}:
                        raise ModelError(STREAM_EOF)
                    raise transport_retry(timeout=False, message=STREAM_EOF, provisional_output=phase == "provisional")
        except openai.APIStatusError as exc:
            retry = http_retry(exc.status_code, exc.response.headers)
            if retry is not None:
                raise retry from exc
            if exc.code == "context_length_exceeded":
                raise ContextWindowError(f"OpenAI generation exceeded the model's input context window (HTTP {exc.status_code}).").rejected_http() from exc
            rejection = classify_media_rejection(exc, request, media.locations)
            raise (rejection or ModelError(f"OpenAI returned HTTP {exc.status_code}.")).rejected_http() from exc
        except (httpx2.TimeoutException, httpx2.NetworkError, httpx2.RemoteProtocolError) as exc:
            raise transport_retry(exc, timeout=isinstance(exc, httpx2.TimeoutException),
                                  provisional_output=local_only and phase == "provisional") from exc
        except openai.APIConnectionError as exc:
            raise transport_retry(exc, timeout=isinstance(exc, openai.APITimeoutError),
                                  provisional_output=local_only and phase == "provisional") from exc
        except openai.APIError as exc:
            # The SDK raises a plain APIError for a nested SSE error before yielding the event.
            if stream is not None and type(exc) is openai.APIError:
                raise _stream_error(exc.code, exc.type, request_id, phase, local_only) from None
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
        calls = ()
        if status != "failed" and not invalid_calls:
            try:
                calls = tuple(
                    ToolCall(item.call_id, item.name, _decode_arguments(item.arguments))
                    for item in function_calls
                )
            except (TypeError, ValueError):
                invalid_calls = True

        refusal = any(
            part.type == "refusal"
            for item in response.output if item.type == "message"
            for part in item.content
        )
        detail = None
        if status == "incomplete":
            detail = response.incomplete_details.reason if response.incomplete_details else None
            stop = {"max_output_tokens": "max_tokens", "content_filter": "refusal"}.get(detail, "error")
        elif status == "failed":
            detail = code
            stop = "context_limit" if detail == "context_length_exceeded" else "error"
        elif invalid_calls:
            detail = "invalid_function_calls"
            stop = "error"
        elif refusal:
            stop = "refusal"
        else:
            stop = "tool_use" if calls else "end_turn"

        usage = response.usage
        return ModelReply(
            message=AssistantMessage(
                response.output_text, calls, NativeContent("openai", tuple(output)),
            ),
            stop_reason=stop,
            provider_stop_reason=status,
            service_tier=response.service_tier,
            provider_detail=detail,
            usage=usage.to_dict() if usage is not None else None,
            tokens=usage.total_tokens if usage is not None else None,
            input_tokens=usage.input_tokens if usage is not None else None,
            replayable=status != "failed" and not invalid_calls,
            refused_calls=tuple((item.name, item.arguments) for item in function_calls)
            if invalid_calls or status == "failed" else (),
        )


def _decode_arguments(arguments: str) -> dict:
    return validate_tool_arguments(json.loads(arguments))


def _has_invalid_saved_arguments(calls: Sequence[ToolCall]) -> bool:
    # Older incomplete Responses records kept raw arguments as a string.
    try:
        for call in calls:
            if not isinstance(call.arguments, dict):
                _decode_arguments(call.arguments)
    except (TypeError, ValueError):
        return True
    return False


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


def _additional_tools(definitions: Sequence[ToolDefinition]) -> dict:
    """Declare tools at this position in the stateless Responses input."""
    return {"type": "additional_tools", "role": "developer", "tools": [_encode_tool(tool) for tool in definitions]}


def _encode_input(conversation: Conversation, media: WireMedia, *, inline_tools: bool = False) -> list[dict]:
    """Replay native output items and encode new user input and tool results."""
    checkpoint = conversation.checkpoint
    items = list(checkpoint.for_protocol("openai")) if checkpoint is not None else []
    discarded_calls: set[str] = set()
    if conversation.restored_tools:
        if not inline_tools:
            raise ModelError("This Responses session cannot replay inline tool definitions.")
        items.append(_additional_tools(conversation.restored_tools))
    for index, message in enumerate(conversation.messages):
        if isinstance(message, AssistantMessage):
            if message.native is None:
                raise ModelError("Responses assistant message is missing its native items.")
            native = message.native.for_protocol("openai")
            discarded_calls.clear()
            # Previously written logs may contain rejected native function
            # items without normalized calls or with truncated arguments.
            has_functions = any(item.get("type") == "function_call" for item in native)
            if has_functions and (not message.calls or _has_invalid_saved_arguments(message.calls)):
                discarded_calls.update(call.id for call in message.calls)
            else:
                items.extend(native)
        elif isinstance(message, ToolMessage):
            items.extend({
                "type": "function_call_output", "call_id": result.call_id, "output": media.tool(result, index),
            } for result in message.results if result.call_id not in discarded_calls)
            if message.loaded_tools:
                if not inline_tools:
                    raise ModelError("This Responses session cannot replay inline tool definitions.")
                items.append(_additional_tools(message.loaded_tools))
        elif message.kind == "final_turn":
            # Same encoding as the note `prepare` appends to the last request.
            items.append({"role": "developer", "content": message.text})
        else:
            items.append({"role": "user", "content": media.user(message, index)})
    return items
