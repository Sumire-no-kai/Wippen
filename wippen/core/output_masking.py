"""Select and record recoverable tool results to replace in a single batch."""

from dataclasses import asdict, dataclass, replace

from .context import _text_tokens
from .events import EventLog
from .messages import AssistantMessage, Conversation, ToolMessage
from .saved_outputs import OutputStore, SavedOutput

RECENT_TOOL_TOKENS = 45_000
MIN_MASK_TOKENS = 5_000
PROTECTED_TOOLS = frozenset({"update_todos", "ask_user", "use_skill", "read_saved_output"})
MASK_NOTICE = "[Older tool output"


@dataclass(frozen=True)
class OutputMask:
    message_index: int
    result_index: int
    call_id: str
    text: str


def protected_tool_uses(conversation: Conversation) -> int:
    """Protect complete recent batches until they cover the recent tool-output band."""
    tokens = uses = 0
    for message in reversed(conversation.messages):
        if isinstance(message, ToolMessage):
            uses += len(message.results)
            tokens += sum(_text_tokens(result.text) for result in message.results)
            if tokens >= RECENT_TOOL_TOKENS:
                break
    return uses


def select_masks(conversation: Conversation, start: int,
                 unavailable: frozenset[str] = frozenset()) -> tuple[OutputMask, ...]:
    """Save the recent band and only replace older, text-only results with a durable ID.

    `unavailable` names saved outputs the caller could not read back. A
    placeholder that points to missing bytes would lose the output for good.
    """
    messages = conversation.messages
    recent = protected_tool_uses(conversation)
    masks = []
    saved_tokens = 0
    for index in range(len(messages) - 1, max(0, start) - 1, -1):
        message = messages[index]
        if not isinstance(message, ToolMessage):
            continue
        if recent:
            recent -= len(message.results)
            continue
        call_message = messages[index - 1] if index else None
        if not isinstance(call_message, AssistantMessage):
            continue
        for result_index, (call, result) in enumerate(zip(call_message.calls, message.results, strict=True)):
            ref = result.saved_output
            if (call.name in PROTECTED_TOOLS or result.content_blocks or ref is None or ref.capped
                    or ref.id in unavailable or result.text.startswith(MASK_NOTICE)):
                continue
            preview = result.text.strip().partition("\n")[0][:120]
            text = f"{MASK_NOTICE} from {call.name}, call {call.id}. {preview}\n{ref.note()}]"
            saved = _text_tokens(result.text) - _text_tokens(text)
            if saved <= 0:
                continue
            masks.append(OutputMask(index, result_index, result.call_id, text))
            saved_tokens += saved
    return tuple(masks) if saved_tokens >= MIN_MASK_TOKENS else ()


def apply_masks(conversation: Conversation, masks: tuple[OutputMask, ...]) -> Conversation:
    """Change result text only. Tool calls, sibling results and native data stay paired."""
    messages = list(conversation.messages)
    seen = set()
    for mask in masks:
        index, result_index = mask.message_index, mask.result_index
        if (type(index) is not int or not 0 <= index < len(messages)
                or not isinstance(batch := messages[index], ToolMessage)
                or type(result_index) is not int or not 0 <= result_index < len(batch.results)
                or (index, result_index) in seen or not isinstance(mask.text, str)):
            raise ValueError("Invalid saved tool-output masking boundary.")
        results = list(batch.results)
        result = results[result_index]
        if result.call_id != mask.call_id or result.content_blocks or result.saved_output is None:
            raise ValueError("Masked result does not match the saved tool call.")
        seen.add((index, result_index))
        results[result_index] = replace(result, text=mask.text)
        messages[index] = replace(batch, results=tuple(results))
    return replace(conversation, messages=tuple(messages))


def mask_context(conversation: Conversation, log: EventLog, *, start: int, turn: int, estimate,
                 store: OutputStore | None = None):
    """Record one masking batch whose saved outputs are present, by default in the log's own store."""
    store = OutputStore(log.path) if store is None else store
    unavailable: set[str] = set()
    while True:
        # Read only the selected outputs, and select again without any that
        # are missing or no longer match their reference.
        masks = select_masks(conversation, start, frozenset(unavailable))
        missing = {ref.id for ref in (_reference(conversation, mask) for mask in masks) if not _readable(store, ref)}
        if not missing:
            break
        unavailable |= missing
    if not masks:
        return conversation
    window = apply_masks(conversation, masks)
    log.append("context.outputs_masked", turn=turn, masks=[asdict(mask) for mask in masks],
               messages_changed=len({mask.message_index for mask in masks}),
               input_tokens_before=estimate(conversation), input_tokens_after=estimate(window))
    return window


def _reference(conversation: Conversation, mask: OutputMask) -> SavedOutput:
    return conversation.messages[mask.message_index].results[mask.result_index].saved_output


def _readable(store: OutputStore, ref: SavedOutput) -> bool:
    # The same size and digest checks that `read_saved_output` applies.
    try:
        store.read_output(ref)
    except (OSError, ValueError):
        return False
    return True
