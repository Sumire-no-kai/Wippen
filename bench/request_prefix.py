"""Offline generation request comparison. Only Report is safe to print."""

import json
import sys
from dataclasses import asdict, dataclass, field
from itertools import pairwise

HISTORY = {"anthropic": "messages", "chat-completions": "messages", "openai": "input", "gemini": "input"}
# Tool schemas and opaque native items can contain user-supplied object keys.
FIELDS = frozenset("""
    model system instructions system_instruction tools messages input content text role type function
    name description parameters input_schema properties required output arguments tool_calls tool_call_id
    id call_id tool definition signature thinking encrypted_content tool_choice generation_config
    max_output_tokens max_tokens reasoning stream store
""".split())


@dataclass(frozen=True)
class Capture:
    protocol: str
    session_id: str = field(repr=False)
    sequence: int
    body: dict = field(repr=False)


@dataclass(frozen=True)
class Report:
    status: str
    cause: str
    path: str | None = None
    history_lengths: tuple[int, int] | None = None
    value_bytes: tuple[int, int] | None = None


def encoded(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def first_change(left, right, path=()):
    """Compare ordered JSON, including number types, object order and removed fields."""
    if isinstance(left, dict) and isinstance(right, dict):
        for old, new in zip(left, right):
            if old != new:
                return (*path, old), left[old], right.get(old)
            change = first_change(left[old], right[old], (*path, old))
            if change:
                return change
        if len(left) != len(right):
            key = next(k for k in (*left, *right) if k not in left or k not in right)
            return (*path, key), left.get(key), right.get(key)
    elif isinstance(left, list) and isinstance(right, list):
        for index, (old, new) in enumerate(zip(left, right)):
            change = first_change(old, new, (*path, index))
            if change:
                return change
        if len(left) != len(right):
            return (*path, min(len(left), len(right))), left, right
    elif type(left) is not type(right) or left != right or (isinstance(left, float) and encoded(left) != encoded(right)):
        return path, left, right
    return None


def safe_path(path):
    return "$" + "".join(f"[{k}]" if isinstance(k, int) else "." + (k if k in FIELDS else "*") for k in path)


def additions(items):
    """Read only the three inline declaration shapes, never a user's tool output."""
    for index, item in enumerate(items):
        if item.get("type") == "additional_tools":
            yield from ((index, tool["name"]) for tool in item["tools"])
        elif item.get("role") == "system":
            for tool in item.get("tools", ()):
                yield index, tool["function"]["name"]
            content = item.get("content")
            if isinstance(content, list):
                for block in content:
                    if block.get("type") == "tool_addition":
                        yield index, block["tool"]["definition"]["name"]


def boundary(after, events, replay):
    """Require a successful event in this interval and an independently reproduced body."""
    if replay is None or encoded(replay) != encoded(after.body):
        return None
    for record in events:
        event, data = record["event"], record["data"]
        if event == "context.compacted" and data.get("status") == "ok" and "window" in data:
            return event
        if event in ("context.outputs_masked", "conversation.rewound", "tool.result_replaced"):
            return event
    return None


def compare(before: Capture, after: Capture, *, events=(), replay=None) -> Report:
    """Compare two decoded generation bodies, allowing only a suffix on the history array."""
    field = HISTORY.get(before.protocol)
    if not field or before.protocol != after.protocol:
        return Report("incomparable", "different or unknown protocols")
    left, right = before.body, after.body
    if not all(isinstance(body, dict) and isinstance(body.get(field), list)
               and isinstance(body.get("model"), str) for body in (left, right)):
        return Report("incomparable", "missing model or history")
    lengths = len(left[field]), len(right[field])
    if before.session_id != after.session_id or left["model"] != right["model"]:
        return Report("new_model_or_session", "different model or session", history_lengths=lengths)
    prefix = {**right, field: right[field][:lengths[0]]}
    interval = [record for record in events if record["session_id"] == after.session_id
                and before.sequence < record["sequence"] <= after.sequence]
    change = first_change(left, prefix)
    if not change:
        if lengths[0] == lengths[1]:
            return Report("identical", "same request", history_lengths=lengths)
        suffix = right[field][lengths[0]:]
        expected = [definition["name"] for row in interval if row["event"] == "tool.loaded"
                    for definition in row["data"]["definitions"]]
        declarations = list(additions(suffix))
        actual = [name for _, name in declarations]
        if actual != expected:
            mismatch = next((i for i, pair in enumerate(zip(actual, expected)) if pair[0] != pair[1]),
                            min(len(actual), len(expected)))
            offset = declarations[mismatch][0] if mismatch < len(actual) else len(suffix)
            return Report("unexpected_change", "unrecorded tool declaration",
                          safe_path((field, lengths[0] + offset)), lengths, (len(encoded(expected)), len(encoded(actual))))
        return Report("append_only", "history grew", history_lengths=lengths)
    path, old, new = change
    sizes = len(encoded(old)), len(encoded(new))
    if path[0] == field:
        intent = boundary(after, interval, replay)
        if intent and first_change({**left, field: []}, {**right, field: []}) is None:
            return Report("incomparable", intent, safe_path(path), lengths, sizes)
        cause = "history shortened" if len(path) == 2 and lengths[1] < lengths[0] else "earlier message changed"
    elif path[0] in ("system", "system_instruction", "instructions"):
        cause = "stable instructions changed"
    else:
        cause = "request option changed"
    if ("tools" in path or "definition" in path) and "properties" not in path:
        cause = "tool renamed" if path[-1] == "name" else "tool definition changed"
    return Report("unexpected_change", cause, safe_path(path), lengths, sizes)


def reports(lines):
    def captures():
        for line in lines:
            row = json.loads(line)
            yield Capture(row["protocol"], row["session_id"], row["sequence"], row["body"]), row

    try:
        for (before, _), (after, row) in pairwise(captures()):
            yield compare(before, after, events=row.get("events", ()), replay=row.get("replay"))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        yield Report("incomparable", "invalid capture stream")


if __name__ == "__main__":
    for report in reports(sys.stdin):
        print(json.dumps(asdict(report)))
