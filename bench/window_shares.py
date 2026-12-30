"""Estimate disjoint parts of the first text request. Print only aggregate counts."""

from collections import Counter
from collections.abc import Iterable
from copy import deepcopy
import json
from pathlib import Path
import re
import sys

from wippen.core.context import _message_tokens, _text_tokens
from wippen.core.memory_items import MEMORY_CONTEXT_HEADING
from wippen.core.messages import UserMessage

RULES = "\n\nPersonal rules\n"
SKILLS = "Available skills:\n"
PARTS = ("system", "rules", "memory", "skills", "tools", "messages")


def prompt_sections(started):
    """Peel recorded suffixes from right to left, as assembled by cli.initial_fields."""
    system = started["system"]
    memory = started.get("memory_context", "")
    if bool(memory) != bool(started.get("memory_loaded")):
        raise ValueError("Missing memory boundary")
    if memory:
        if (not memory.startswith(MEMORY_CONTEXT_HEADING) or memory.count(MEMORY_CONTEXT_HEADING) != 1
                or not system.endswith(memory)):
            raise ValueError("Changed memory suffix")
        system = system.removesuffix(memory)
    if MEMORY_CONTEXT_HEADING in system:
        raise ValueError("Ambiguous memory boundary")

    personal = ""
    ids = [item for scope in started["rules"].values() for item in scope["ids"]]
    if system.count(RULES) != int(bool(ids)):
        raise ValueError("Missing or ambiguous rules boundary")
    if ids:
        system, header, body = system.partition(RULES)
        if re.findall(r"^- \[([^]]+)\] ", body, re.M) != ids:
            raise ValueError("Rule IDs do not agree")
        personal = header + body
    workspace = started.get("workspace_instructions", "")
    if workspace and (system.count(workspace) != 1 or not system.endswith(workspace)):
        raise ValueError("Changed workspace suffix")
    return system.removesuffix(workspace), workspace + personal, memory


def tool_sections(definitions):
    """Assign the listing and name enum to skills, leaving the loader in tools."""
    def size(items):
        return _text_tokens(json.dumps(items, ensure_ascii=False))

    total = size(definitions)
    tools = deepcopy(definitions)
    loaders = [tool for tool in tools if tool.get("name") == "use_skill"]
    if not loaders:
        return total, 0
    loader, = loaders
    prefix, listing = loader["description"].split(SKILLS)
    names = loader["parameters"]["properties"]["name"].pop("enum")
    if not names or re.findall(r"^- ([a-z0-9-]+): ", listing, re.M) != names:
        raise ValueError("Skill list does not agree with enum")
    loader["description"] = prefix
    base = size(tools)
    return base, total - base


def estimate(started):
    system, rules, memory = prompt_sections(started)
    tools, skills = tool_sections(started["tools"])
    if started.get("draft_attachment_count") or not isinstance(started["task"], str):
        raise ValueError("Expected a text task")
    # Attribute the rounded prefix once, even if multiple sections share a token.
    base = _text_tokens(system)
    with_rules = _text_tokens(system + rules)
    return dict(system=base, rules=with_rules - base, memory=_text_tokens(system + rules + memory) - with_rules,
                tools=tools, skills=skills, messages=_message_tokens(UserMessage(started["task"])))


def first_request(records: Iterable[dict]) -> Counter:
    iterator = iter(records)
    head = next(iterator, None)
    if head is None:
        return Counter(missing=1)
    checked = None
    started = head["data"]
    valid = head["event"] == "session.started"
    for row in iterator:
        kind, data = row["event"], row["data"]
        if kind == "model.finished":
            reported = data.get("input_tokens")
            if type(reported) is not int or reported <= 0:
                break
            result = Counter(requests=1, reported=reported)
            try:
                if not valid or data.get("attempt") != 1 or data.get("turn") != 1:
                    raise ValueError("Unsupported request")
                sections = estimate(started)
                if sum(sections.values()) != checked:
                    raise ValueError("Cannot reproduce the recorded estimate")
            except (KeyError, TypeError, ValueError, AttributeError):
                # A partial split can make the other sections look more precise than they are.
                result.update(unsupported=1, unallocated=reported)
                return result
            result.update({f"estimated_{key}": sections[key] for key in PARTS})
            delta = reported - checked
            result.update(excess=max(0, -delta))
            if abs(delta) * 10 > reported:
                result.update(unallocated=reported)
            else:
                result.update(within_ten_percent=1, unallocated=max(0, delta))
            return result
        if kind not in ("mcp.server", "turn.started", "context.checked", "model.started"):
            valid = False
        if kind == "context.checked" and data.get("source") == "estimate":
            checked = data["input_tokens"]
        if kind == "turn.started" and not data.get("allow_tools"):
            valid = False
    return Counter(missing=1)


def measure(paths):
    counts = Counter()
    for path in paths:
        with path.open(encoding="utf-8") as source:
            counts.update(first_request(map(json.loads, source)))
    return counts


if __name__ == "__main__":
    if len(sys.argv) == 1:
        sys.exit("Usage: python -m bench.window_shares SESSION.jsonl ...")
    totals = measure(map(Path, sys.argv[1:]))
    print(json.dumps(totals, indent=2, sort_keys=True))
