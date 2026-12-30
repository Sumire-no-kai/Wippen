"""Encode an active conversation as Anthropic Messages."""

import json
from base64 import b64encode
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import replace
from functools import partial

import anthropic
import httpx2

from ..core.attachments import ContentBlock, ImageBlock, TextBlock
from ..core.context import DEFAULT_OUTPUT_TOKENS, CompactedTurn, InputCount, PreparedTurn
from .retries import StreamUsage, http_retry, stream_retry, transport_retry
from .media import MESSAGES_INPUTS, SessionMedia, WireMedia
from .media_rejection import classify_messages_media_rejection
from .reasoning import OPENROUTER_BENCHMARK_MODELS, OPENROUTER_MESSAGES_URL
from ..core.output_masking import MIN_MASK_TOKENS, PROTECTED_TOOLS, protected_tool_uses
from ..core.messages import (
    FINAL_TURN, AssistantMessage, CompactionError, ContextWindowError, Conversation, ModelError,
    ModelReply, NativeContent, ToolCall, ToolMessage, UserMessage, validate_tool_arguments,
)
from ..tools.tool_loading import ToolLoading
from ..core.tool_registry import ToolDefinition
from ..tools.file_tools import DEFAULT_TOOL_DEFINITIONS

REQUEST_OPTIONS = {"max_tokens": DEFAULT_OUTPUT_TOKENS}
CLEAR_BETA = "context-management-2025-06-27"
COMPACTION_BETA = "compact-2026-09-04"
INLINE_TOOLS_BETA = "inline-tools-2026-09-15"
INLINE_TOOL_MODELS = {"claude-haiku-5-5"}
# Models that accept `output_config.effort`, all of which accept `low`, its
# lowest level. Other models return an error for the field.
# https://platform.claude.com/docs/en/build-with-claude/effort (checked 2026-12-08)
EFFORT_MODELS = frozenset({
    "claude-fable-5-2", "claude-mythos-5-2", "claude-fable-5-1", "claude-mythos-5-1", "claude-fable-5",
    "claude-mythos-5", "claude-mythos-preview", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5",
    "claude-sonnet-5", "claude-haiku-5-5", "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6",
    "claude-sonnet-4-6", "claude-opus-4-5-20251101",
})
OPENROUTER_REASONING_OPTIONS = {
    "thinking": {"type": "adaptive", "display": "updates"},
    "context_management": {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]},
}
OPENROUTER_REASONING_BETAS = ("interleaved-thinking-2025-05-14", CLEAR_BETA, "effort-2025-11-24",
                             "thinking-display-updates-2026-08-18")


class AnthropicSession(SessionMedia):
    """Encode Anthropic content blocks in their original order for replay."""

    native_tool_errors = True
    allow_unknown_tool_media = True

    def encode_part(self, block: ContentBlock) -> dict:
        if isinstance(block, TextBlock):
            return {"type": "text", "text": block.text}
        return {
            "type": "image" if isinstance(block, ImageBlock) else "document",
            "source": {"type": "base64", "media_type": block.media_type, "data": b64encode(block.data).decode("ascii")},
        }

    def __init__(
        self, client: anthropic.Anthropic, model: str, system: str,
        output_tokens: int = DEFAULT_OUTPUT_TOKENS, *,
        clear_old_at: int | None = None, prompt_cache: bool = False, protect_clear_tools: bool = False,
        tools: Sequence[ToolDefinition] = DEFAULT_TOOL_DEFINITIONS,
        final_turn_prompt: str = FINAL_TURN, request_options: dict | None = None,
    ):
        """Fix the client, model, system prompt and provider options for the run."""
        endpoint = str(getattr(client, "base_url", "")).rstrip("/")
        super().__init__(MESSAGES_INPUTS if endpoint == "https://api.anthropic.com" and model == "claude-haiku-5-5" else None)
        self._client = client
        self._model = model
        self._system = system
        self._output_tokens = output_tokens
        self._final_turn_prompt = final_turn_prompt
        self._clear_old_at = clear_old_at
        self._protect_clear_tools = protect_clear_tools
        self._prompt_cache = prompt_cache
        options = request_options or {}
        output_config = options.get("output_config")
        self._output_config = {"output_config": output_config} if output_config else {}
        self._openrouter = endpoint == OPENROUTER_MESSAGES_URL and model in OPENROUTER_BENCHMARK_MODELS
        self._openrouter_reasoning = {key: options[key] for key in OPENROUTER_REASONING_OPTIONS if key in options}
        if self._openrouter:
            # Use the local count estimate and the built-in handoff for this gateway.
            self.compact_window = None
        self.tool_loading = ToolLoading(
            tools, enabled=model in INLINE_TOOL_MODELS
            and str(getattr(client, "base_url", "")).rstrip("/") == "https://api.anthropic.com",
        )
        self.tools = tuple(_encode_tool(tool) for tool in self.tool_loading.startup_tools)

    def sent_tools(self, conversation: Conversation) -> tuple[dict, ...]:
        """The signed summary carries the restored definitions, so no request repeats them."""
        return tuple(self.tools)

    def prepare_handoff(self, conversation: Conversation):
        return self.prepare(conversation, allow_tools=False, final_turn_note=False)

    def prepare(
        self,
        conversation: Conversation,
        *,
        allow_tools: bool,
        final_turn_note: bool = True,
    ) -> PreparedTurn[ModelReply]:
        """Encode the core's snapshot once, including any retained signed summary."""
        self.validate_media_window(conversation)
        media = WireMedia(self)
        messages = _encode_messages(conversation, media, inline_tools=self.tool_loading.active)
        tail = conversation.messages[-1] if conversation.messages else None
        latest_batch = tail
        if isinstance(tail, UserMessage) and tail.kind == "compaction_resume":
            # The appended reminder still belongs to the retained tool batch.
            latest_batch = conversation.messages[-2] if len(conversation.messages) > 1 else None
        results = latest_batch.results if isinstance(latest_batch, ToolMessage) else ()
        if not allow_tools and final_turn_note:
            messages.append({"role": "system", "content": self._final_turn_prompt})

        request = {
            "model": self._model, "system": self._system, "tools": list(self.tools),
            "tool_choice": {"type": "auto" if allow_tools else "none"}, "messages": messages, **self._output_config,
        }
        if not self.tools and not self.tool_loading.active:
            # A request without tools leaves both fields out. `none` is the
            # documented default when no tools are provided (Define tools,
            # https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools,
            # checked 2026-12-08). Requests with tools are unchanged.
            del request["tools"], request["tool_choice"]
        # A signed summary must retain its beta header during both count and
        # generation. Service-side clearing preserves the original call inputs.
        betas = [COMPACTION_BETA] if conversation.checkpoint is not None else []
        if self._openrouter and self._openrouter_reasoning:
            request.update(self._openrouter_reasoning)
            betas.extend(OPENROUTER_REASONING_BETAS)
        if self.tool_loading.active:
            # Fix the capability header at startup, before any inline schema
            # appears, and send it to both generation and token counting.
            betas.append(INLINE_TOOLS_BETA)
        if self._clear_old_at is not None and results:
            betas.append(CLEAR_BETA)
            edit = {
                "type": "clear_tool_uses_20250919",
                "trigger": {"type": "input_tokens", "value": self._clear_old_at},
                "keep": {"type": "tool_uses", "value": max(1, len(results))},
                "clear_tool_inputs": False,
            }
            if self._protect_clear_tools:
                media_calls = {
                    result.call_id for message in conversation.messages if isinstance(message, ToolMessage)
                    for result in message.results if result.content_blocks
                }
                # `exclude_tools` works on names, not calls, so protecting a
                # media result also keeps every text result of the same tool.
                # Whether to accept that or let media be cleared is an open
                # author decision; this keeps the conservative choice.
                media_tools = {
                    call.name for message in conversation.messages if isinstance(message, AssistantMessage)
                    for call in message.calls if call.id in media_calls
                }
                # The context editing guide (checked 2026-12-06) does not say
                # whether names this request does not declare are accepted, so
                # list only the startup tools and definitions loaded inline.
                declared = {tool["name"] for tool in self.tools} | {
                    definition.name for definition in conversation.loaded_tool_definitions()
                }
                edit.update(
                    keep={"type": "tool_uses", "value": max(1, protected_tool_uses(conversation))},
                    clear_at_least={"type": "input_tokens", "value": MIN_MASK_TOKENS},
                )
                if excluded := sorted((PROTECTED_TOOLS | media_tools) & declared):
                    edit["exclude_tools"] = excluded
            request["context_management"] = {"edits": [edit]}
        if betas:
            request["betas"] = betas
        if self._prompt_cache:
            request["cache_control"] = {"type": "ephemeral"}
        return self._prepared(request, media, conversation if isinstance(tail, ToolMessage) and results else None)

    def _prepared(
        self, request: dict, media: WireMedia, source: Conversation | None = None,
    ) -> PreparedTurn[ModelReply]:
        """Bind all context operations to the same ordered Messages payload."""
        return PreparedTurn(
            self._output_tokens,
            None if self._openrouter else partial(self._count_input, request, media),
            partial(self._send, request, media),
            partial(self._compact, request, source) if source is not None and not self._openrouter else None,
            send_at_limit=lambda limit, mark, show: self._send(request, media, mark, show, output_tokens=limit),
        )

    def _messages_api(self, request: dict):
        """Select the beta Messages resource only when the request uses a beta."""
        return self._client.beta.messages if request.get("betas") else self._client.messages

    def _count_input(self, request: dict, media: WireMedia) -> InputCount:
        """Forecast the input with the official Messages token count endpoint."""
        try:
            count = self._messages_api(request).count_tokens(**request)
            edits = getattr(count, "context_management", None)
            original = getattr(edits, "original_input_tokens", None)
            # Standalone compaction receives the history before generation edits.
            return InputCount(count.input_tokens, original, {"input_tokens_before_edits": original})
        except anthropic.APIStatusError as exc:
            retry = http_retry(exc.status_code, exc.response.headers, operation="token count")
            rejection = classify_messages_media_rejection(exc, request, media.locations)
            raise (retry or rejection or _status_error(exc, "token count").rejected_http()) from exc
        except anthropic.APIConnectionError as exc:
            raise transport_retry(exc, timeout=isinstance(exc, anthropic.APITimeoutError)) from exc
        except anthropic.APIError as exc:
            raise ModelError(f"Anthropic token count failed ({type(exc).__name__}).") from exc

    def _compact(self, request: dict, conversation: Conversation) -> CompactedTurn[ModelReply]:
        """Request a signed summary at a complete tool boundary and prepare its continuation."""
        history = request["messages"]
        closing = history[-1:] if request.get("tool_choice", {"type": "none"})["type"] == "none" else []
        boundary = len(history) - len(closing)
        tail = Conversation(conversation.task, conversation.messages[-2:])
        retained = _encode_messages(tail, WireMedia(self), inline_tools=self.tool_loading.active)
        source = history[:boundary - len(retained)]
        # On-demand compaction is a separate native request. The model's
        # latest tool call and its result stay together after the summary.
        # Preserve the exact adjacent suffix so signed thinking stays valid.
        block, usage, tokens, stop_reason = self._summarize(source, request.get("tools", []))
        latest = conversation.latest_input()
        replacement = Conversation(
            conversation.task,
            (*conversation.messages[-2:], UserMessage(
                "Resume the original task below from the signed conversation summary. "
                "Completed tool calls described there already happened. "
                "Keep earlier constraints and continue the latest request."
                + (f"\n\nLatest request:\n{latest[:300]}" if latest else ""),
                kind="compaction_resume",
            )),
            NativeContent("anthropic", (block,)),
            restored_tools=_restored_tools(conversation, block),
        )
        return CompactedTurn(
            self.prepare(replacement, allow_tools=not closing), replacement, usage, tokens,
            stop_reason, retained_tool_batch=True,
        )

    def compact_window(self, conversation: Conversation, keep: int, reminder: str | None) -> CompactedTurn[ModelReply]:
        """Summarize all but the last `keep` messages between two user inputs, for `/compact`.

        On-demand compaction (checked 2026-12-01) accepts messages that end
        with the model's answer. The signed block goes first in the next
        request and the kept messages follow it unchanged, so their thinking
        stays valid. `manual_compaction.check_plan` has already placed the cut.
        """
        cut = len(conversation.messages) - keep
        head = replace(conversation, messages=conversation.messages[:cut])
        source = _encode_messages(head, WireMedia(self), inline_tools=self.tool_loading.active)
        block, usage, tokens, stop_reason = self._summarize(source, list(self.tools))
        kept = conversation.messages[cut:]
        replacement = Conversation(
            conversation.task,
            (*kept, UserMessage(reminder, kind="compaction_resume")) if reminder else kept,
            NativeContent("anthropic", (block,)),
            restored_tools=_restored_tools(conversation, block),
        )
        return CompactedTurn(self.prepare(replacement, allow_tools=True), replacement, usage, tokens, stop_reason)

    def _summarize(self, messages: list[dict], tools: list[dict]) -> tuple[dict, dict, int, str]:
        """Ask for a signed summary of `messages`; return the block, usage, billed tokens and stop reason."""
        try:
            reply = self._client.beta.messages.create(
                model=self._model, max_tokens=self._output_tokens,
                system=self._system, tools=tools, messages=messages,
                betas=[COMPACTION_BETA, *([INLINE_TOOLS_BETA] if self.tool_loading.active else [])],
                compaction={"type": "summarize"}, **self._output_config,
            )
        except anthropic.APIStatusError as exc:
            retry = http_retry(exc.status_code, exc.response.headers, operation="compaction")
            raise (retry or _status_error(exc, "compaction").rejected_http()) from exc
        except anthropic.APIConnectionError as exc:
            raise transport_retry(exc, timeout=isinstance(exc, anthropic.APITimeoutError)) from exc
        except anthropic.APIError as exc:
            raise ModelError(f"Anthropic compaction failed ({type(exc).__name__}).") from exc
        usage = reply.usage.to_dict()
        # The native endpoint bills the summary in iterations and reports no
        # generation in the top-level usage fields.
        tokens = sum(_usage_tokens(item) for item in usage.get("iterations") or [])
        if reply.stop_reason != "compaction" or len(reply.content) != 1:
            raise CompactionError(
                reply.stop_reason or "unknown", usage, tokens,
                context_overflow=reply.stop_reason == "model_context_window_exceeded",
            )
        block = reply.content[0].to_dict()
        if block.get("type") != "compaction" or not block.get("signature"):
            raise CompactionError("invalid_signature", usage, tokens)
        return block, usage, tokens, reply.stop_reason

    def _send(
        self, request: dict, media: WireMedia, on_output: Callable[[], None], on_text: Callable[[str], None],
        *, output_tokens: int | None = None,
    ) -> ModelReply:
        """Read a terminal SDK response before committing any assistant blocks."""
        with StreamUsage() as report:
            return self._read(request, media, on_output, on_text, output_tokens, report)

    def _read(
        self, request: dict, media: WireMedia, on_output: Callable[[], None], on_text: Callable[[str], None],
        output_tokens: int | None, report: StreamUsage,
    ) -> ModelReply:
        tool_blocks = {}
        tool_input_fragments: dict[int, list[str]] = {}

        def invalid_batch(detail: str) -> ModelError:
            error = ModelError(detail)
            error.refused_calls = tuple(
                (block.name, "".join(tool_input_fragments.get(index, ())) or json.dumps(block.input))
                for index, block in sorted(tool_blocks.items())
            )
            return error

        # Thinking and calls to local tools can be replayed until the message ends.
        provisional = True
        try:
            with self._messages_api(request).stream(max_tokens=output_tokens or self._output_tokens, **request) as stream:
                for event in stream:
                    if event.type == "message_delta" and event.delta.stop_reason is not None:
                        # The SDK snapshot combines input at message_start with the
                        # cumulative output count. An initial estimate alone is not final.
                        usage = stream.current_message_snapshot.usage.to_dict()
                        if all(type(usage.get(key)) is int for key in ("input_tokens", "output_tokens")):
                            report.usage = usage
                            report.tokens = _usage_tokens(usage)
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
                    elif event.type == "content_block_start":
                        on_output()
                        if event.content_block.type == "tool_use":
                            tool_blocks[event.index] = event.content_block
                        provisional = provisional and event.content_block.type in {"thinking", "redacted_thinking", "tool_use"}
                else:
                    raise transport_retry(timeout=False, message="Anthropic stream ended before message_stop.",
                                          provisional_output=provisional)
        except anthropic.APIStatusError as exc:
            if 200 <= exc.status_code < 300:
                body = exc.body.get("error", exc.body) if isinstance(exc.body, dict) else {}
                code = body.get("type") if isinstance(body, dict) else None
                retry = stream_retry(code if isinstance(code, str) else None)
                if retry is not None:
                    retry.provisional_output = provisional
                raise (retry or ModelError("Anthropic returned an error in the message stream.")) from exc
            retry = http_retry(exc.status_code, exc.response.headers)
            rejection = classify_messages_media_rejection(exc, request, media.locations)
            raise (retry or rejection or _status_error(exc, "generation").rejected_http()) from exc
        except (httpx2.TimeoutException, httpx2.NetworkError, httpx2.RemoteProtocolError) as exc:
            raise transport_retry(exc, timeout=isinstance(exc, httpx2.TimeoutException),
                                  provisional_output=provisional) from exc
        except anthropic.APIConnectionError as exc:
            raise transport_retry(exc, timeout=isinstance(exc, anthropic.APITimeoutError),
                                  provisional_output=provisional) from exc
        except anthropic.APIError as exc:
            raise ModelError(f"Anthropic request failed ({type(exc).__name__}).") from exc
        except (ValueError, IndexError) as exc:
            # The SDK parses tool input while it streams and stops at malformed
            # JSON. The fragments then lack the part that it refused.
            raise invalid_batch("Anthropic returned an invalid message stream.") from exc

        reason = message.stop_reason
        if reason is None:
            raise ModelError("Anthropic did not report a stop reason.")
        calls = []
        for index, block in enumerate(message.content):
            if block.type != "tool_use":
                continue
            arguments = block.input
            if reason == "tool_use":
                # The SDK snapshot can expose partially parsed JSON while
                # streaming. Validate the complete buffer before dispatch.
                try:
                    fragments = "".join(tool_input_fragments.get(index, []))
                    arguments = validate_tool_arguments(json.loads(fragments) if fragments else block.input)
                except (TypeError, ValueError) as exc:
                    raise invalid_batch("Anthropic returned incomplete or invalid tool arguments.") from exc
            calls.append(ToolCall(block.id, block.name, arguments))
        if reason == "tool_use" and (
            not calls
            or any(not isinstance(call.id, str) or not call.id.strip() for call in calls)
            or len({call.id for call in calls}) != len(calls)
        ):
            raise invalid_batch("Anthropic returned an invalid set of tool call IDs.")

        content = [block.to_dict() for block in message.content]
        usage = message.usage
        usage_data = usage.to_dict()
        edits = getattr(message, "context_management", None)
        return ModelReply(
            message=AssistantMessage(
                "".join(block.text for block in message.content if block.type == "text"),
                tuple(calls), NativeContent("anthropic", tuple(content)),
            ),
            stop_reason={
                "end_turn": "end_turn", "stop_sequence": "end_turn", "tool_use": "tool_use",
                "max_tokens": "max_tokens", "refusal": "refusal", "pause_turn": "incomplete",
                "model_context_window_exceeded": "context_limit",
            }.get(reason, "error"),
            provider_stop_reason=reason,
            usage=usage_data,
            tokens=_usage_tokens(usage_data),
            input_tokens=sum(usage_data.get(key) or 0 for key in (
                "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
            )),
            context_edits=edits.to_dict() if edits is not None else None,
        )


def _restored_tools(conversation: Conversation, block: dict) -> tuple[ToolDefinition, ...]:
    """The loaded tool definitions the signed summary says it carries forward."""
    compacted_tool_names = {
        change["tool"]["definition"]["name"] for change in (block.get("tool_changes") or ())
        if change["type"] == "tool_addition" and change["tool"]["type"] == "tool_definition"
    }
    return tuple(
        definition for definition in conversation.loaded_tool_definitions()
        if definition.name in compacted_tool_names
    )


def _status_error(exc: anthropic.APIStatusError, operation: str) -> ModelError:
    """Classify the documented 400 without surfacing provider-echoed input."""
    body = exc.body if isinstance(exc.body, dict) else {}
    error = body.get("error", body)
    if (exc.status_code == 400 and isinstance(error, dict) and error.get("type") == "invalid_request_error"
            and isinstance(error.get("message"), str) and error["message"].lower().startswith("prompt is too long")):
        return ContextWindowError(f"Anthropic {operation} exceeded the model's input context window (HTTP {exc.status_code}).")
    return ModelError(f"Anthropic {operation} returned HTTP {exc.status_code}.")


def _encode_tool(tool: ToolDefinition) -> dict:
    """Use the same schema for a top-level tool and a tool added by value."""
    return {"name": tool.name, "description": tool.description, "input_schema": deepcopy(tool.parameters)}


def tool_addition_position(messages: Sequence, batch_index: int) -> int:
    """Place an addition after new user input without crossing an assistant reply.

    A tool-result reminder alone is folded into its tool-result group. A
    new input starts another user message, so a system tool declaration
    must follow that message rather than precede it.
    """
    position = batch_index
    for index in range(batch_index + 1, len(messages)):
        message = messages[index]
        if not isinstance(message, UserMessage) or message.kind == "final_turn":
            break
        if message.kind == "input" or position != batch_index:
            position = index
    return position


def _encode_messages(conversation: Conversation, media: WireMedia, *, inline_tools: bool = False) -> list[dict]:
    """Encode each core message without rebuilding signed assistant blocks."""
    messages = []
    checkpoint = conversation.checkpoint
    if checkpoint is not None:
        messages.append({"role": "assistant", "content": list(checkpoint.for_protocol("anthropic"))})
    additions = {}
    tool_group = None
    for index, message in enumerate(conversation.messages):
        if isinstance(message, AssistantMessage):
            tool_group = None
            if message.native is None:
                raise ModelError("Anthropic assistant message is missing its native blocks.")
            messages.append({"role": "assistant", "content": list(message.native.for_protocol("anthropic"))})
        elif isinstance(message, ToolMessage):
            results = [
                {
                    "type": "tool_result", "tool_use_id": result.call_id,
                    "content": media.tool(result, index), "is_error": result.is_error,
                }
                for result in message.results
            ]
            messages.append({"role": "user", "content": results})
            tool_group = results if message.loaded_tools else None
            if message.loaded_tools:
                if not inline_tools:
                    raise ModelError("This Messages session cannot replay inline tool definitions.")
                position = tool_addition_position(conversation.messages, index)
                additions[position] = {"role": "system", "content": [
                    {"type": "tool_addition", "tool": {"type": "tool_definition", "definition": _encode_tool(tool)}}
                    for tool in message.loaded_tools
                ]}
        elif message.kind == "final_turn":
            tool_group = None
            messages.append({"role": "system", "content": message.text})
        elif message.kind == "compaction_resume" and tool_group is not None:
            # Keep the existing wire representation of a retained batch's
            # reminder, even if a later new input defers the declaration.
            tool_group.append({"type": "text", "text": message.text})
        else:
            tool_group = None
            messages.append({"role": "user", "content": media.user(message, index)})
        if addition := additions.pop(index, None):
            messages.append(addition)
    return messages


def _usage_tokens(usage: dict) -> int:
    """Count each Anthropic input category and the reported output exactly once."""
    return sum(usage.get(key) or 0 for key in (
        "input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
    ))
